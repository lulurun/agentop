//! This computer's `agentop serve`, run by the app for as long as it is open.
//!
//! On open, the app uses a service that already answers on the configured port, such as
//! one run by systemd or started by hand, and leaves it running on close. Otherwise it
//! starts `agentop serve --host 127.0.0.1` itself and stops it gracefully on close. tmux
//! owns the sessions, so they keep running either way.
//!
//! The PID of a service the app started is kept in `state/desktop-serve.pid`, so that a
//! copy of the app that replaced itself in an update, or that crashed, still stops it.

use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

pub const DEFAULT_PORT: u16 = 9775;
const START_TIMEOUT: Duration = Duration::from_secs(30);
/// The service gives open terminals 5 seconds to close, then stops.
const STOP_TIMEOUT: Duration = Duration::from_secs(10);

pub fn data_dir() -> Option<PathBuf> {
    if let Some(path) = std::env::var_os("AGENTOP_HOME") {
        return Some(PathBuf::from(path));
    }
    home_dir().map(|home| home.join(".agentop"))
}

fn home_dir() -> Option<PathBuf> {
    std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(PathBuf::from)
}

#[derive(Deserialize, Default)]
pub struct ConfigFile {
    pub port: Option<u16>,
    pub tls_cert: Option<String>,
}

pub fn read_config() -> ConfigFile {
    data_dir()
        .and_then(|dir| std::fs::read_to_string(dir.join("config.toml")).ok())
        .and_then(|text| toml::from_str(&text).ok())
        .unwrap_or_default()
}

/// Where this computer's service answers. Always loopback: the app starts it on
/// 127.0.0.1, whatever `host` the config gives for `agentop serve` run by hand.
pub fn local_url(config: &ConfigFile) -> String {
    let scheme = if config.tls_cert.is_some() { "https" } else { "http" };
    format!("{scheme}://127.0.0.1:{}", config.port.unwrap_or(DEFAULT_PORT))
}

pub fn log_path() -> Option<PathBuf> {
    data_dir().map(|dir| dir.join("logs").join("desktop-serve.log"))
}

fn pid_path() -> Option<PathBuf> {
    data_dir().map(|dir| dir.join("state").join("desktop-serve.pid"))
}

#[derive(Serialize, Clone, Debug, PartialEq)]
#[serde(tag = "state", rename_all = "snake_case")]
pub enum Startup {
    Starting,
    /// The app's own copy of agentop isn't installed: the start page shows setup.
    NeedsSetup,
    Ready { url: String },
    Failed { message: String, log: Option<String> },
}

pub struct Service {
    inner: Mutex<Inner>,
}

struct Inner {
    startup: Startup,
    /// Set while a service this app started is running.
    owned: Option<u32>,
    /// Set while starting, to notice a service that exits before it answers.
    child: Option<Child>,
}

impl Service {
    pub fn new() -> Self {
        Service {
            inner: Mutex::new(Inner { startup: Startup::Starting, owned: None, child: None }),
        }
    }

    pub fn startup(&self) -> Startup {
        self.inner.lock().unwrap().startup.clone()
    }

    /// Before starting in the background, so that nobody reads an earlier failure meanwhile.
    pub fn mark_starting(&self) {
        self.set(Startup::Starting);
    }

    pub fn owns_service(&self) -> bool {
        self.inner.lock().unwrap().owned.is_some()
    }

    /// Use the service that answers, or start one. Blocks until it answers or fails.
    pub fn start(&self) -> Startup {
        let config = read_config();
        let url = local_url(&config);
        let port = config.port.unwrap_or(DEFAULT_PORT);
        self.set(Startup::Starting);

        // The app's own agentop asks, so the check always matches the service it runs.
        let Some(bin) = health_bin() else {
            return self.set(Startup::NeedsSetup);
        };
        match health(&bin, port) {
            Health::Healthy => {
                // Started by an earlier copy of this app: still this app's to stop.
                let adopted = read_pid().filter(|pid| alive(*pid));
                self.inner.lock().unwrap().owned = adopted;
                return self.set(Startup::Ready { url });
            }
            // Starting another would only fail on the busy port.
            Health::NotHealthy(message) => return self.set(Startup::Failed { message, log: log_display() }),
            Health::NotAnswering => {}
        }
        {
            let mut inner = self.inner.lock().unwrap();
            if let Some(child) = inner.child.as_mut() {
                if matches!(child.try_wait(), Ok(None)) {
                    // Already starting, from another call.
                    drop(inner);
                    return self.wait(&bin, port, url);
                }
            }
        }
        match spawn(port) {
            Ok(child) => {
                let pid = child.id();
                write_pid(pid);
                let mut inner = self.inner.lock().unwrap();
                inner.owned = Some(pid);
                inner.child = Some(child);
            }
            Err(message) => return self.set(Startup::Failed { message, log: log_display() }),
        }
        self.wait(&bin, port, url)
    }

    fn wait(&self, bin: &Path, port: u16, url: String) -> Startup {
        let mut check = match health_command(bin, port, START_TIMEOUT).spawn() {
            Ok(check) => check,
            Err(e) => return self.set(Startup::Failed { message: format!("Couldn't run {}: {e}", bin.display()), log: log_display() }),
        };
        loop {
            if let Ok(Some(_)) = check.try_wait() {
                return match Health::from_output(check.wait_with_output()) {
                    Health::Healthy => self.set(Startup::Ready { url }),
                    Health::NotAnswering => self.set(Startup::Failed {
                        message: format!("The service didn't answer on port {port} within {} seconds.", START_TIMEOUT.as_secs()),
                        log: log_display(),
                    }),
                    Health::NotHealthy(message) => self.set(Startup::Failed { message, log: log_display() }),
                };
            }
            let exited = {
                let mut inner = self.inner.lock().unwrap();
                match inner.child.as_mut().map(|child| child.try_wait()) {
                    Some(Ok(Some(status))) => {
                        inner.child = None;
                        inner.owned = None;
                        Some(status.code())
                    }
                    _ => None,
                }
            };
            if let Some(code) = exited {
                let _ = check.kill();
                let _ = check.wait();
                remove_pid();
                return self.set(Startup::Failed { message: exit_message(code), log: log_display() });
            }
            std::thread::sleep(Duration::from_millis(200));
        }
    }

    fn set(&self, startup: Startup) -> Startup {
        self.inner.lock().unwrap().startup = startup.clone();
        startup
    }

    /// Stop the service if this app started it. A service it found running stays.
    pub fn stop(&self) {
        let (pid, child) = {
            let mut inner = self.inner.lock().unwrap();
            (inner.owned.take(), inner.child.take())
        };
        let Some(pid) = pid else { return };
        terminate(pid, child);
        remove_pid();
    }
}

fn exit_message(code: Option<i32>) -> String {
    match code {
        // What a shell returns for a command it can't find.
        Some(127) => "The app's copy of agentop is missing. Run setup again.".into(),
        Some(code) => format!("agentop serve exited with status {code} before it answered."),
        None => "agentop serve was stopped before it answered.".into(),
    }
}

fn log_display() -> Option<String> {
    log_path().map(|path| path.display().to_string())
}

/// The app's copy of `agentop serve` on loopback, with its output in the log.
///
/// Through the user's login shell, interactive so that it reads the same files a
/// terminal does: an app opened from the desktop gets a short PATH, which may lack
/// tmux and the agent tools. `exec` keeps the PID the service's own.
fn spawn(port: u16) -> Result<Child, String> {
    let log_file = log_path().ok_or("No home folder to keep the service's log in.")?;
    if let Some(dir) = log_file.parent() {
        std::fs::create_dir_all(dir).map_err(|e| format!("Can't create {}: {e}", dir.display()))?;
    }
    let open = || {
        std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&log_file)
            .map_err(|e| format!("Can't write {}: {e}", log_file.display()))
    };
    let (out, err) = (open()?, open()?);
    let mut args = vec!["serve".to_string(), "--host".into(), "127.0.0.1".into(), "--port".into(), port.to_string()];

    let mut command = if let Some(bin) = std::env::var_os("AGENTOP_BIN") {
        let mut command = Command::new(bin);
        command.args(&args);
        command
    } else {
        // The app's copy follows release tags; a checkout of one's own follows main.
        args.extend(["--update-from".into(), "release".into()]);
        let bin = crate::setup::agentop_bin().ok_or("No home folder to find agentop in.")?;
        login_shell_command(&bin, &args)
    };
    command.stdin(Stdio::null()).stdout(out).stderr(err);
    detach(&mut command);
    command.spawn().map_err(|e| format!("Couldn't start agentop serve: {e}"))
}

/// Its own session, with no controlling terminal. In only its own process group, an app
/// started from a terminal made the interactive login shell a background job there, and
/// the first rc file to touch the terminal stopped it (SIGTTOU) before it ran agentop.
/// Also keeps a Ctrl+C meant for `npm run dev` from reaching the service.
pub fn detach(command: &mut Command) {
    #[cfg(unix)]
    unsafe {
        use std::os::unix::process::CommandExt;
        command.pre_exec(|| {
            if libc::setsid() == -1 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    #[cfg(not(unix))]
    let _ = command;
}

#[cfg(unix)]
fn login_shell_command(bin: &std::path::Path, args: &[String]) -> Command {
    let shell = std::env::var("SHELL").unwrap_or_else(|_| "/bin/sh".into());
    let quoted = format!("'{}'", bin.display().to_string().replace('\'', "'\\''"));
    let mut command = Command::new(shell);
    command.arg("-ilc").arg(format!("exec {quoted} {}", args.join(" ")));
    command
}

#[cfg(not(unix))]
fn login_shell_command(bin: &std::path::Path, args: &[String]) -> Command {
    let mut command = Command::new(bin);
    command.args(args);
    command
}

/// What `agentop service health` said, by its exit code: 0, 1, or anything else.
#[derive(Debug, PartialEq)]
pub enum Health {
    Healthy,
    NotAnswering,
    NotHealthy(String),
}

impl Health {
    fn from_output(output: std::io::Result<std::process::Output>) -> Health {
        match output {
            Ok(output) => match output.status.code() {
                Some(0) => Health::Healthy,
                Some(1) => Health::NotAnswering,
                _ => {
                    let said = String::from_utf8_lossy(&output.stderr).trim().to_string();
                    Health::NotHealthy(if said.is_empty() { format!("agentop service health failed: {}", output.status) } else { said })
                }
            },
            Err(e) => Health::NotHealthy(format!("Couldn't run agentop service health: {e}")),
        }
    }
}

/// The agentop to ask: `AGENTOP_BIN`, or the app's own copy once set up.
fn health_bin() -> Option<PathBuf> {
    if let Some(bin) = std::env::var_os("AGENTOP_BIN") {
        return Some(PathBuf::from(bin));
    }
    crate::setup::installed().then(crate::setup::agentop_bin).flatten()
}

fn health_command(bin: &Path, port: u16, wait: Duration) -> Command {
    let mut command = Command::new(bin);
    command
        .args(["service", "health", "--host", "127.0.0.1", "--port", &port.to_string()])
        .args(["--wait", &wait.as_secs().to_string()])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped());
    command
}

pub fn health(bin: &Path, port: u16) -> Health {
    Health::from_output(health_command(bin, port, Duration::ZERO).output())
}

fn read_pid() -> Option<u32> {
    std::fs::read_to_string(pid_path()?).ok()?.trim().parse().ok()
}

fn write_pid(pid: u32) {
    if let Some(path) = pid_path() {
        if let Some(dir) = path.parent() {
            let _ = std::fs::create_dir_all(dir);
        }
        let _ = std::fs::write(path, pid.to_string());
    }
}

fn remove_pid() {
    if let Some(path) = pid_path() {
        let _ = std::fs::remove_file(path);
    }
}

#[cfg(unix)]
fn alive(pid: u32) -> bool {
    // Signal 0 checks that the process exists and can be signalled, without sending anything.
    unsafe { libc::kill(pid as libc::pid_t, 0) == 0 }
}

#[cfg(not(unix))]
fn alive(_pid: u32) -> bool {
    false
}

/// SIGTERM, which the service handles by closing terminals and exiting; SIGKILL if it hasn't
/// gone by the timeout. On Windows, which has no SIGTERM, it is killed.
#[cfg(unix)]
fn terminate(pid: u32, child: Option<Child>) {
    let mut child = child;
    unsafe {
        libc::kill(pid as libc::pid_t, libc::SIGTERM);
    }
    let deadline = Instant::now() + STOP_TIMEOUT;
    while Instant::now() < deadline {
        let gone = match child.as_mut() {
            // Reaps our own child, so that it doesn't linger as a zombie that looks alive.
            Some(child) => !matches!(child.try_wait(), Ok(None)),
            None => !alive(pid),
        };
        if gone {
            return;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    unsafe {
        libc::kill(pid as libc::pid_t, libc::SIGKILL);
    }
    if let Some(mut child) = child {
        let _ = child.wait();
    }
}

#[cfg(not(unix))]
fn terminate(_pid: u32, child: Option<Child>) {
    if let Some(mut child) = child {
        let _ = child.kill();
        let _ = child.wait();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;

    #[test]
    fn local_url_is_always_loopback() {
        assert_eq!(local_url(&ConfigFile::default()), "http://127.0.0.1:9775");
        let config = ConfigFile { port: Some(9000), tls_cert: Some("c".into()) };
        assert_eq!(local_url(&config), "https://127.0.0.1:9000");
    }

    /// A stand-in for agentop that exits with `code`, saying `said` on stderr, and keeps its arguments.
    fn fake_agentop(name: &str, code: i32, said: &str) -> (PathBuf, PathBuf) {
        use std::os::unix::fs::PermissionsExt;
        let dir = std::env::temp_dir().join(format!("agentop-desktop-health-{}-{name}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let (bin, argv) = (dir.join("agentop"), dir.join("argv"));
        let script = format!("#!/bin/sh\necho \"$@\" > '{}'\necho '{said}' >&2\nexit {code}\n", argv.display());
        std::fs::write(&bin, script).unwrap();
        std::fs::set_permissions(&bin, std::fs::Permissions::from_mode(0o755)).unwrap();
        (bin, argv)
    }

    #[test]
    fn asks_agentop_about_loopback_on_the_port() {
        let (bin, argv) = fake_agentop("args", 0, "");
        assert_eq!(health(&bin, 9123), Health::Healthy);
        let asked = std::fs::read_to_string(argv).unwrap();
        assert_eq!(asked.trim(), "service health --host 127.0.0.1 --port 9123 --wait 0");
    }

    #[test]
    fn exit_1_is_nothing_answering() {
        let (bin, _) = fake_agentop("down", 1, "Nothing is answering");
        assert_eq!(health(&bin, 9123), Health::NotAnswering);
    }

    #[test]
    fn any_other_exit_is_not_healthy_with_what_agentop_said() {
        let (bin, _) = fake_agentop("other", 2, "answered with 404");
        assert_eq!(health(&bin, 9123), Health::NotHealthy("answered with 404".into()));
    }

    #[test]
    fn a_missing_agentop_is_not_healthy() {
        assert!(matches!(health(Path::new("/nonexistent/agentop"), 9123), Health::NotHealthy(_)));
    }

    #[test]
    fn a_closed_port_does_not_answer_the_real_agentop() {
        let Some(bin) = std::env::var_os("AGENTOP_BIN") else { return };
        let port = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
        assert_eq!(health(Path::new(&bin), port), Health::NotAnswering);
    }

    #[test]
    fn a_missing_command_is_explained() {
        assert!(exit_message(Some(127)).contains("Run setup again"));
        assert!(exit_message(Some(1)).contains("status 1"));
    }

    /// Starts the real `agentop serve` in a throwaway home on a spare port, then stops it.
    /// Run with `AGENTOP_BIN=$(which agentop) cargo test -- --ignored`, or with HOME set
    /// up by `setup_installs` to start the app's copy.
    #[test]
    #[ignore]
    fn starts_and_stops_a_real_service() {
        let home = std::env::temp_dir().join(format!("agentop-desktop-it-{}", std::process::id()));
        std::fs::create_dir_all(&home).unwrap();
        let port = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
        std::fs::write(home.join("config.toml"), format!("port = {port}\n")).unwrap();
        std::env::set_var("AGENTOP_HOME", &home);

        let service = Service::new();
        let startup = service.start();
        assert_eq!(startup, Startup::Ready { url: format!("http://127.0.0.1:{port}") }, "log: {:?}", log_display());
        assert!(service.owns_service());
        let pid = read_pid().expect("pid file");

        // A second copy of the app, as after an update, finds it running and adopts it.
        let again = Service::new();
        assert!(matches!(again.start(), Startup::Ready { .. }));
        assert!(again.owns_service());

        service.stop();
        assert_eq!(health(&health_bin().unwrap(), port), Health::NotAnswering);
        assert!(!alive(pid));
        assert!(read_pid().is_none());

        std::env::remove_var("AGENTOP_HOME");
        let _ = std::fs::remove_dir_all(&home);
    }
}

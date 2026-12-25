//! Whether a PID is still the process the app started, and signals sent only to it.
//!
//! A PID alone proves nothing: once the service ends, the system gives the number to
//! another process. The app saves the PID with the process's start time, and checks both
//! before every signal. Only unix has this; Windows adopts nothing and signals nothing by PID.

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Standing {
    /// The process the app started.
    Verified,
    /// Nothing runs at the PID, or only a zombie.
    Gone,
    /// Another process holds the PID, so the one the app started has ended.
    Replaced,
    /// Cannot tell, so nothing is signalled.
    Unverifiable,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Owner {
    pub pid: u32,
    pub started: String,
}

impl Owner {
    /// The PID file's content: the PID, a tab, the start time. A reader that expects only a number fails on it.
    pub fn to_line(&self) -> String {
        format!("{}\t{}", self.pid, self.started)
    }

    /// None for anything but a PID and a start time: a file without one cannot be shown to name the service.
    pub fn from_line(line: &str) -> Option<Owner> {
        let (pid, started) = line.trim().split_once('\t')?;
        let started = started.trim();
        if started.is_empty() {
            return None;
        }
        Some(Owner { pid: pid.trim().parse().ok().filter(|pid| signalable(*pid))?, started: started.to_string() })
    }
}

/// kill(2) takes 0 for the caller's process group and -1 for everything the caller may signal.
fn signalable(pid: u32) -> bool {
    pid > 1 && pid <= i32::MAX as u32
}

#[derive(Debug, PartialEq)]
enum Look {
    Gone,
    Zombie,
    Running(String),
    Unreadable,
}

#[cfg(unix)]
mod unix {
    use super::{signalable, Look, Owner, Standing};
    use std::process::Command;
    use std::time::{Duration, Instant};

    /// The token to save for a process just started.
    pub fn start_of(pid: u32) -> Option<String> {
        match look(pid) {
            Look::Running(token) => Some(token),
            _ => None,
        }
    }

    pub fn standing(owner: &Owner) -> Standing {
        if !signalable(owner.pid) {
            return Standing::Unverifiable;
        }
        match look(owner.pid) {
            Look::Gone | Look::Zombie => Standing::Gone,
            Look::Unreadable => Standing::Unverifiable,
            Look::Running(token) if token == owner.started => Standing::Verified,
            Look::Running(_) => Standing::Replaced,
        }
    }

    #[cfg(target_os = "linux")]
    fn look(pid: u32) -> Look {
        look_proc(pid, "/proc")
    }

    #[cfg(not(target_os = "linux"))]
    fn look(pid: u32) -> Look {
        look_ps(pid)
    }

    /// Start time in clock ticks since boot, with the boot's ID, so that a reboot is not the same moment.
    #[cfg(target_os = "linux")]
    pub(super) fn look_proc(pid: u32, root: &str) -> Look {
        let stat = match std::fs::read_to_string(format!("{root}/{pid}/stat")) {
            Ok(stat) => stat,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Look::Gone,
            Err(_) => return Look::Unreadable,
        };
        // The name in parentheses may hold spaces and parentheses: the fields follow its last one.
        let Some((_, after)) = stat.rsplit_once(')') else { return Look::Unreadable };
        let fields: Vec<&str> = after.split_whitespace().collect();
        let (Some(state), Some(ticks)) = (fields.first(), fields.get(19)) else { return Look::Unreadable };
        if *state == "Z" || *state == "X" {
            return Look::Zombie;
        }
        if ticks.parse::<u64>().is_err() {
            return Look::Unreadable;
        }
        match std::fs::read_to_string(format!("{root}/sys/kernel/random/boot_id")) {
            Ok(boot) => Look::Running(format!("proc:{}:{ticks}", boot.trim())),
            Err(_) => Look::Unreadable,
        }
    }

    /// Where there is no /proc: the start time ps prints, to the second.
    #[allow(dead_code)]
    pub(super) fn look_ps(pid: u32) -> Look {
        let output = Command::new("ps")
            .env("LC_ALL", "C")
            .args(["-o", "stat=", "-o", "lstart=", "-p", &pid.to_string()])
            .output();
        let Ok(output) = output else { return Look::Unreadable };
        let text = String::from_utf8_lossy(&output.stdout);
        let mut words = text.split_whitespace();
        let Some(state) = words.next() else {
            // ps exits 1 and prints nothing for a PID with no process.
            return if output.status.code() == Some(1) { Look::Gone } else { Look::Unreadable };
        };
        if state.starts_with('Z') {
            return Look::Zombie;
        }
        let started: Vec<&str> = words.collect();
        if started.is_empty() {
            return Look::Unreadable;
        }
        Look::Running(format!("ps:{}", started.join(" ")))
    }

    /// Signal the process if it is verified at this moment. On Linux a pidfd, opened before the check,
    /// keeps the number from changing hands between the check and the signal.
    fn send(owner: &Owner, signal: i32) -> Standing {
        #[cfg(target_os = "linux")]
        let fd = if signalable(owner.pid) {
            let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, owner.pid as libc::pid_t, 0) };
            if fd < 0 && std::io::Error::last_os_error().raw_os_error() == Some(libc::ESRCH) {
                return Standing::Gone;
            }
            fd
        } else {
            -1
        };
        let found = standing(owner);
        let sent = if found != Standing::Verified {
            None
        } else {
            #[cfg(target_os = "linux")]
            let sent = if fd >= 0 {
                let null: *const libc::siginfo_t = std::ptr::null();
                Some(unsafe { libc::syscall(libc::SYS_pidfd_send_signal, fd as libc::c_int, signal, null, 0) } == 0)
            } else {
                None
            };
            #[cfg(not(target_os = "linux"))]
            let sent: Option<bool> = None;
            Some(sent.unwrap_or_else(|| unsafe { libc::kill(owner.pid as libc::pid_t, signal) == 0 }))
        };
        #[cfg(target_os = "linux")]
        if fd >= 0 {
            unsafe { libc::close(fd as libc::c_int) };
        }
        match sent {
            None => found,
            Some(true) => Standing::Verified,
            Some(false) => match std::io::Error::last_os_error().raw_os_error() {
                Some(libc::ESRCH) => Standing::Gone,
                _ => Standing::Unverifiable,
            },
        }
    }

    /// SIGTERM, then SIGKILL after `grace`, each sent only while the owner is verified.
    /// Gone once it has ended, Replaced if another process took its PID, Unverifiable if it was never
    /// shown to be the app's; Verified if it still runs.
    pub fn terminate(owner: &Owner, grace: Duration, kill_wait: Duration) -> Standing {
        let first = send(owner, libc::SIGTERM);
        if first != Standing::Verified {
            return first;
        }
        let after = wait_gone(owner, grace);
        if after != Standing::Verified {
            return after;
        }
        let killed = send(owner, libc::SIGKILL);
        if killed != Standing::Verified {
            return killed;
        }
        wait_gone(owner, kill_wait)
    }

    fn wait_gone(owner: &Owner, wait: Duration) -> Standing {
        let deadline = Instant::now() + wait;
        loop {
            let found = standing(owner);
            if found != Standing::Verified || Instant::now() >= deadline {
                return found;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
    }
}

#[cfg(unix)]
pub use unix::{standing, start_of, terminate};

#[cfg(not(unix))]
pub fn start_of(_pid: u32) -> Option<String> {
    None
}

#[cfg(not(unix))]
pub fn standing(_owner: &Owner) -> Standing {
    Standing::Unverifiable
}

#[cfg(not(unix))]
pub fn terminate(_owner: &Owner, _grace: std::time::Duration, _kill_wait: std::time::Duration) -> Standing {
    Standing::Unverifiable
}

/// Tests that write a script they then run must not overlap a fork: a child forked while the file is
/// open for writing holds it until it execs, and running the script then fails with "text file busy".
#[cfg(test)]
pub static SPAWN_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::process::{Child, Command, Stdio};
    use std::time::Duration;

    fn sleeper(script: &str) -> Child {
        let _fork = crate::identity::SPAWN_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        Command::new("sh").args(["-c", script]).stdout(Stdio::null()).spawn().unwrap()
    }

    fn owner_of(child: &Child) -> Owner {
        Owner { pid: child.id(), started: start_of(child.id()).expect("a start time") }
    }

    fn alive(child: &mut Child) -> bool {
        matches!(child.try_wait(), Ok(None))
    }

    struct Reap(Child);
    impl Drop for Reap {
        fn drop(&mut self) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }

    const GRACE: Duration = Duration::from_millis(400);

    #[test]
    fn a_line_with_a_tab_is_read_back_and_a_plain_pid_is_not() {
        let owner = Owner { pid: 4242, started: "ps:Thu Dec 25 15:29:00 2026".into() };
        assert_eq!(Owner::from_line(&format!("{}\n", owner.to_line())), Some(owner.clone()));
        // What an older app reads: it parses the whole file as a number, which this is not.
        assert!(owner.to_line().trim().parse::<u32>().is_err());
        assert_eq!(Owner::from_line("4242"), None);
        assert_eq!(Owner::from_line("4242\n"), None);
        assert_eq!(Owner::from_line("4242\t"), None);
        assert_eq!(Owner::from_line("abc\tproc:x:1"), None);
        assert_eq!(Owner::from_line("-1\tproc:x:1"), None);
        assert_eq!(Owner::from_line(""), None);
    }

    #[test]
    fn pids_that_address_more_than_one_process_are_malformed() {
        for pid in [0u32, 1, i32::MAX as u32 + 1, u32::MAX] {
            assert_eq!(Owner::from_line(&format!("{pid}\tproc:x:1")), None, "{pid}");
            assert_eq!(standing(&Owner { pid, started: "proc:x:1".into() }), Standing::Unverifiable, "{pid}");
        }
    }

    #[test]
    fn a_running_process_with_its_start_time_is_verified() {
        let child = Reap(sleeper("sleep 30"));
        assert_eq!(standing(&owner_of(&child.0)), Standing::Verified);
    }

    #[test]
    fn another_start_time_means_replaced() {
        let child = Reap(sleeper("sleep 30"));
        let owner = Owner { started: "proc:other:1".into(), ..owner_of(&child.0) };
        assert_eq!(standing(&owner), Standing::Replaced);
    }

    #[test]
    fn an_exited_child_is_gone_whether_or_not_it_was_reaped() {
        let mut child = sleeper("sleep 30");
        let owner = owner_of(&child);
        child.kill().unwrap();
        std::thread::sleep(Duration::from_millis(100));
        assert_eq!(standing(&owner), Standing::Gone, "a zombie");
        child.wait().unwrap();
        assert_eq!(standing(&owner), Standing::Gone, "reaped");
    }

    #[test]
    fn an_unreadable_process_is_unverifiable() {
        assert_eq!(look_proc_for_test("/nonexistent-proc-root", std::process::id()), Standing::Gone);
        let dir = std::env::temp_dir().join(format!("agentop-identity-{}", std::process::id()));
        std::fs::create_dir_all(dir.join("77")).unwrap();
        std::fs::write(dir.join("77/stat"), "77 (x) S garbage").unwrap();
        assert_eq!(look_proc_for_test(dir.to_str().unwrap(), 77), Standing::Unverifiable);
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[cfg(target_os = "linux")]
    fn look_proc_for_test(root: &str, pid: u32) -> Standing {
        match unix::look_proc(pid, root) {
            Look::Gone | Look::Zombie => Standing::Gone,
            Look::Unreadable => Standing::Unverifiable,
            Look::Running(_) => Standing::Verified,
        }
    }

    #[cfg(not(target_os = "linux"))]
    fn look_proc_for_test(_root: &str, _pid: u32) -> Standing {
        Standing::Gone
    }

    #[test]
    fn ps_reads_the_same_process_the_same_way_twice_and_tells_gone() {
        let mut child = sleeper("sleep 30");
        let fork = SPAWN_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let (a, b) = (unix::look_ps(child.id()), unix::look_ps(child.id()));
        drop(fork);
        assert!(matches!(a, Look::Running(_)) && a == b, "{a:?}");
        child.kill().unwrap();
        child.wait().unwrap();
        let _fork = SPAWN_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        assert_eq!(unix::look_ps(child.id()), Look::Gone);
    }

    #[test]
    fn a_verified_process_is_stopped_by_sigterm() {
        let mut child = sleeper("sleep 30");
        assert_eq!(terminate(&owner_of(&child), GRACE, GRACE), Standing::Gone);
        let status = child.wait().unwrap();
        assert_eq!(std::os::unix::process::ExitStatusExt::signal(&status), Some(libc::SIGTERM));
    }

    #[test]
    fn a_process_ignoring_sigterm_is_killed_after_the_grace() {
        let mut child = sleeper("trap '' TERM; while true; do sleep 1; done");
        std::thread::sleep(Duration::from_millis(300));
        assert_eq!(terminate(&owner_of(&child), GRACE, Duration::from_secs(3)), Standing::Gone);
        let status = child.wait().unwrap();
        assert_eq!(std::os::unix::process::ExitStatusExt::signal(&status), Some(libc::SIGKILL));
    }

    #[test]
    fn a_replaced_process_is_not_signalled() {
        let mut child = Reap(sleeper("sleep 30"));
        let replaced = Owner { started: "proc:other:1".into(), ..owner_of(&child.0) };
        assert_eq!(terminate(&replaced, GRACE, GRACE), Standing::Replaced);
        std::thread::sleep(Duration::from_millis(300));
        assert!(alive(&mut child.0));
    }

    #[test]
    fn an_unverifiable_owner_is_not_signalled_though_its_pid_is_live() {
        let mut child = Reap(sleeper("sleep 30"));
        // Not signalable pids are refused outright; a live pid whose process cannot be read is simulated by a bad /proc root.
        assert_eq!(terminate(&Owner { pid: 1, started: "x".into() }, GRACE, GRACE), Standing::Unverifiable);
        assert_eq!(terminate(&Owner { pid: 0, started: "x".into() }, GRACE, GRACE), Standing::Unverifiable);
        #[cfg(target_os = "linux")]
        {
            let dir = std::env::temp_dir().join(format!("agentop-identity-live-{}", std::process::id()));
            std::fs::create_dir_all(dir.join(child.0.id().to_string())).unwrap();
            std::fs::write(dir.join(format!("{}/stat", child.0.id())), "garbage").unwrap();
            assert_eq!(super::unix::look_proc(child.0.id(), dir.to_str().unwrap()), Look::Unreadable);
            std::fs::remove_dir_all(&dir).unwrap();
        }
        std::thread::sleep(Duration::from_millis(300));
        assert!(alive(&mut child.0));
    }

    #[test]
    fn a_gone_process_is_not_signalled() {
        let mut child = sleeper("sleep 30");
        let owner = owner_of(&child);
        child.kill().unwrap();
        child.wait().unwrap();
        assert_eq!(terminate(&owner, GRACE, GRACE), Standing::Gone);
    }
}

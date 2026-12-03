import { useEffect, useState, type ReactNode } from "react";
import type { FileEntry, FileListing } from "../api/client";
import { platform } from "../platform";
import { useFileViewer } from "../plugins/Slot";
import { useActiveClient, useApp } from "../store";
import { ReloadIcon } from "./icons";
import { Section } from "./Section";
import type { FileRef } from "../tabs";
import { folderKey, useFileTree } from "../fileTree";

/**
 * A file in a list. With a file viewer enabled it opens in a tab in the right
 * group. Without one, clicking copies its path.
 */
export function FileRow({ file, absolute, children }: { file: FileRef | null; absolute: string; children: ReactNode }) {
  const viewer = useFileViewer();
  const openTab = useApp((s) => s.openTab);
  if (!viewer || !file) {
    return (
      <button type="button" className="file-row" title="Copy path" onClick={() => void platform.copyText(absolute)}>
        {children}
      </button>
    );
  }
  return (
    <button
      type="button"
      className="file-row"
      title={absolute}
      onClick={() => openTab({ kind: "file", file }, "right")}
    >
      {children}
    </button>
  );
}

type Tree = "workdir" | "memory";

function Node({ sessionId, tree, entry, root, version }: { sessionId: string; tree: Tree; entry: FileEntry; root: string; version: number }) {
  const connection = useApp((s) => s.activeId);
  const key = folderKey(connection, sessionId, tree, root, entry.path);
  const open = useFileTree((s) => s.open.has(key));
  const toggle = useFileTree((s) => s.toggle);

  if (!entry.is_dir) {
    return (
      <li>
        <FileRow absolute={`${root}/${entry.path}`} file={{ sessionId, source: tree, path: entry.path }}>
          <span className="file-glyph" aria-hidden="true" />
          <span>{entry.name}</span>
        </FileRow>
      </li>
    );
  }
  return (
    <li>
      <button type="button" className="file-row" aria-expanded={open} onClick={() => toggle(key)}>
        <span className="file-glyph" aria-hidden="true">{open ? "−" : "+"}</span>
        <span>{entry.name}</span>
      </button>
      {open && <Directory sessionId={sessionId} tree={tree} path={entry.path} version={version} />}
    </li>
  );
}

function Directory({ sessionId, tree, path, version }: { sessionId: string; tree: Tree; path: string; version: number }) {
  const client = useActiveClient();
  const connection = useApp((s) => s.activeId);
  // A listing shows only for the folder it was read from: a pending read for another session or connection shows nothing yet.
  const target = JSON.stringify([connection, sessionId, tree, path]);
  const [read, setRead] = useState<{ target: string; listing: FileListing | null; failed: boolean } | null>(null);

  useEffect(() => {
    let cancelled = false;
    const list = tree === "memory" ? client.memoryFiles : client.files;
    list(sessionId, path).then(
      (listing) => !cancelled && setRead({ target, listing, failed: false }),
      () => !cancelled && setRead({ target, listing: null, failed: true }),
    );
    return () => {
      cancelled = true;
    };
  }, [client, target, sessionId, tree, path, version]);

  const current = read?.target === target ? read : null;
  const listing = current?.listing ?? null;
  const failed = current?.failed ?? false;
  if (failed) return <p className="file-note">Could not read this folder.</p>;
  if (!listing) return null;
  return (
    <ul className={path ? undefined : "file-list"}>
      {!path && tree === "memory" && <li className="file-note">{listing.root}</li>}
      {listing.entries.length === 0 && !path && <li className="file-note">This directory is empty.</li>}
      {listing.entries.map((entry) => (
        <Node key={entry.path} sessionId={sessionId} tree={tree} entry={entry} root={listing.root} version={version} />
      ))}
      {listing.truncated && <li className="file-note">Showing the first {listing.entries.length} items.</li>}
    </ul>
  );
}

/** Whether the session's agent tool keeps notes for its project, which only Claude Code does. */
function useHasMemory(sessionId: string, version: number): boolean {
  const client = useActiveClient();
  const [has, setHas] = useState(false);
  useEffect(() => {
    let cancelled = false;
    client.memoryFiles(sessionId).then(
      (listing) => !cancelled && setHas(listing.entries.length > 0),
      () => !cancelled && setHas(false),
    );
    return () => {
      cancelled = true;
    };
  }, [client, sessionId, version]);
  return has;
}

export function FilesSection({ sessionId, tool }: { sessionId: string; tool: string | null }) {
  const [tab, setTab] = useState<"all" | "memory">("all");
  // Bumped by Reload: every list shown fetches again, keeping open folders open.
  const [version, setVersion] = useState(0);
  const hasMemory = useHasMemory(sessionId, version);
  const shown = tab === "memory" && !hasMemory ? "all" : tab;
  return (
    <Section
      id="files"
      title="Files"
      action={
        <button type="button" className="icon section-action" aria-label="Reload files" title="Reload files" onClick={() => setVersion((v) => v + 1)}>
          <ReloadIcon />
        </button>
      }
    >
      {hasMemory && (
        <div className="file-filters" role="group" aria-label="File filters">
          <button type="button" aria-pressed={shown === "all"} onClick={() => setTab("all")}>Directory</button>
          <button
            type="button"
            aria-pressed={shown === "memory"}
            title="The notes the agent tool keeps for this project"
            onClick={() => setTab("memory")}
          >
            {tool ? `${tool[0].toUpperCase()}${tool.slice(1)} memory` : "Memory"}
          </button>
        </div>
      )}
      {shown === "all" && <Directory sessionId={sessionId} tree="workdir" path="" version={version} />}
      {shown === "memory" && <Directory sessionId={sessionId} tree="memory" path="" version={version} />}
    </Section>
  );
}

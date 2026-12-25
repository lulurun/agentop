/** Going where a choice in the command palette leads, on whichever service that is. */
import { useApp, currentFeature, isShown, layoutIn, layoutReady, ownerOf, projectOf, tabSession, type ViewOwner } from "../store";
import { afterDraw, focusInside, OVERLAYS } from "../layoutActions";
import { focusedTab, sameContent, type TabContent } from "../tabs";
import type { Destination } from "./types";

const LAND_MS = 5000;
let trips = 0;

const nobodyHasFocus = () => !document.activeElement || document.activeElement === document.body;

/** Give the keyboard to the area shown: to what takes typing there, else as Ctrl+Shift+W and E do. */
export function focusShownArea() {
  const area = document.querySelector<HTMLElement>(".workbench:not([hidden]) .tab-group[data-focused]");
  if (!area) return;
  const visible = (el: HTMLElement) => !el.closest("[hidden]") && el.getClientRects().length > 0;
  // A watched terminal drops what is typed: the input bar below it is what takes it.
  const typed = [...area.querySelectorAll<HTMLElement>(".tab-body .terminal:not([data-typing]) .xterm-helper-textarea, .tab-body textarea:not(.xterm-helper-textarea)")].find(visible);
  // A phone's keyboard comes up when asked for only.
  if (typed && window.matchMedia?.("(pointer: coarse)").matches) return;
  if (typed) typed.focus();
  else focusInside(area.dataset.area === "left" ? "left-area" : "right-area");
}

/** Once what was gone to is on screen, it takes the keyboard, unless the person has put it elsewhere or gone on. */
function land(owner: ViewOwner, trip: number, shown: () => boolean) {
  const until = Date.now() + LAND_MS;
  const look = () => {
    if (trip !== trips || !nobodyHasFocus() || Date.now() > until || !isShown(useApp.getState(), owner)) return;
    if (!shown()) requestAnimationFrame(look);
    else afterDraw(() => trip === trips && nobodyHasFocus() && focusShownArea());
  };
  requestAnimationFrame(look);
}

/** Everything shown was replaced: the area now shown takes the keyboard, unless the person puts it elsewhere first. */
export function landHere() {
  if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
  const owner = ownerOf(useApp.getState());
  land(owner, ++trips, () => layoutReady(useApp.getState(), owner.feature));
}

/** The service, the feature and the project at once; the tab goes into that view's own tabs, whatever is shown by then. */
export async function go(to: Destination): Promise<void> {
  const trip = ++trips;
  const app = useApp.getState;
  if (!app().connections.some((c) => c.id === to.connection)) return;
  if (app().activeId !== to.connection) app().switchTo(to.connection);
  if (to.feature) app().setFeature(to.feature);
  // On a narrow screen a side panel would cover it.
  if (window.innerWidth < OVERLAYS) {
    if (app().leftOpen) app().toggleLeft();
    if (app().rightOpen) app().toggleRight();
  }
  const feature = to.feature ?? currentFeature(app());
  if (to.enter) await to.enter();
  else if (to.project !== undefined && to.project !== projectOf(app(), feature)) await app().setProject(feature, to.project);
  const owner: ViewOwner = { connection: to.connection, feature, project: to.project === undefined ? projectOf({ ...app(), activeId: to.connection }, feature) : to.project ?? undefined };
  if (to.content) app().openTabIn(owner, to.content, to.area ?? "left");
  if (trip !== trips || app().activeId !== to.connection) return;
  const here: ViewOwner = to.enter ? { connection: to.connection, feature: currentFeature(app()), project: projectOf(app(), currentFeature(app())) } : owner;
  land(here, trip, () => layoutReady(app(), here.feature) && (!to.content || focusedOn(here, to.content)));
}

function focusedOn(owner: ViewOwner, content: TabContent): boolean {
  const tab = focusedTab(layoutIn(useApp.getState(), owner));
  // A fixed tab may stand for the session.
  return !!tab && (sameContent(tab.content, content) || (content.kind === "session" && tabSession(useApp.getState().sessions, tab.content) === content.sessionId));
}

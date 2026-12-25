import { useContext, useEffect, useState, type RefObject } from "react";
import { AreaHidden } from "../terminal/areaHidden";

/** Its area shown, in view and in a visible window. */
export function useOnScreen(ref: RefObject<HTMLElement | null>): boolean {
  const areaHidden = useContext(AreaHidden);
  const [inView, setInView] = useState(true);
  const [visible, setVisible] = useState(() => document.visibilityState !== "hidden");
  useEffect(() => {
    const changed = () => setVisible(document.visibilityState !== "hidden");
    document.addEventListener("visibilitychange", changed);
    return () => document.removeEventListener("visibilitychange", changed);
  }, []);
  useEffect(() => {
    if (!ref.current || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver((entries) => setInView(entries[entries.length - 1].isIntersecting));
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, [ref]);
  return !areaHidden && inView && visible;
}

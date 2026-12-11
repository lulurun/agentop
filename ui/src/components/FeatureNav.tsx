import { featureKey } from "../hotkeys";
import { currentFeature, useApp } from "../store";
import { featuresFor, type FeatureInfo } from "../features";
import { Select } from "./Select";

export function useFeatures(): { list: FeatureInfo[]; current: FeatureInfo } {
  const plugins = useApp((s) => s.plugins);
  const id = useApp(currentFeature);
  const list = featuresFor(plugins);
  return { list, current: list.find((w) => w.id === id) ?? list[0] };
}

/** The selected service's features. The current one is highlighted and can't be clicked. */
export function FeatureNav() {
  const { list, current } = useFeatures();
  const setFeature = useApp((s) => s.setFeature);
  return (
    <>
      <nav className="features" aria-label="Features">
        {list.map((w, index) => {
          const here = w.id === current.id;
          return (
            <button
              key={w.id}
              type="button"
              aria-current={here ? "page" : undefined}
              aria-disabled={here || undefined}
              title={featureKey(index) ? `${w.label} (${featureKey(index)})` : w.label}
              onClick={() => !here && setFeature(w.id)}
            >
              {w.label}
            </button>
          );
        })}
      </nav>
      <Select
        className="features-compact"
        variant="ghost"
        compact
        aria-label="Feature"
        value={current.id}
        options={list.map((w) => ({ value: w.id, label: w.label }))}
        onChange={(id) => setFeature(id as FeatureInfo["id"])}
      />
    </>
  );
}

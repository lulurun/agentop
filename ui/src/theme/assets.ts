import { fontAlias, type FontRole, type Identity } from "./grammar";
import type { ThemePackage } from "./package";

const assetWaitMs = 3000;

export type ThemeAssets = {
  faces: { role: FontRole; face: FontFace }[];
  image?: string;
  fontFailed: boolean;
  imageFailed: boolean;
};

async function bounded<T>(work: Promise<T>): Promise<T | undefined> {
  let deadline: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      work,
      new Promise<undefined>((resolve) => { deadline = setTimeout(resolve, assetWaitMs); }),
    ]);
  } catch {
    return undefined;
  } finally {
    clearTimeout(deadline);
  }
}

export async function prepareAssets(theme: ThemePackage, record?: Identity): Promise<ThemeAssets> {
  async function loadFonts() {
    return Promise.all(theme.fonts.map(async ({ role, weight, bytes }) => {
      const face = new FontFace(record ? fontAlias(record, role) : "agentop-theme-import", bytes.buffer, { weight: String(weight) });
      await face.load();
      return { role, face };
    }));
  }
  async function loadImage() {
    const image = theme.image;
    if (!image) return;
    const decoded = await createImageBitmap(new Blob([image.bytes], { type: image.type }));
    decoded.close();
    return image.url;
  }
  const [faces, image] = await Promise.all([
    theme.fonts.length ? bounded(loadFonts()) : [],
    theme.image ? bounded(loadImage()) : undefined,
  ]);
  return { faces: faces ?? [], image, fontFailed: !faces, imageFailed: !!theme.image && !image };
}

export function assignAssetAliases(assets: ThemeAssets, record: Identity) {
  for (const { role, face } of assets.faces) face.family = fontAlias(record, role);
}

import fs from 'node:fs/promises';
import path from 'node:path';
import process from 'node:process';
import {fileURLToPath} from 'node:url';
import {bundle} from '@remotion/bundler';
import {renderMedia, selectComposition} from '@remotion/renderer';

const runtimeRoot = path.dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const valueAfter = (flag) => {
  const index = args.indexOf(flag);
  if (index < 0 || !args[index + 1]) throw new Error(`Missing ${flag}`);
  return args[index + 1];
};
const optionalValueAfter = (flag) => {
  const index = args.indexOf(flag);
  return index >= 0 && args[index + 1] ? args[index + 1] : null;
};

const specPath = path.resolve(valueAfter('--spec'));
const workRoot = path.resolve(valueAfter('--work-root'));
const outputPath = path.resolve(valueAfter('--output'));
const cacheDir = path.resolve(valueAfter('--cache'));
const browserExecutable = optionalValueAfter('--browser-executable');
const inputProps = JSON.parse(await fs.readFile(specPath, 'utf8'));
const audioRequested = Boolean(
  inputProps.musicPath
  || inputProps.narrationPath
  || (inputProps.scenes || []).some((scene) => scene.type === 'video' && Number(scene.volume ?? 1) > 0)
);

await fs.mkdir(path.dirname(outputPath), {recursive: true});
await fs.mkdir(cacheDir, {recursive: true});
const serveUrl = await bundle({
  entryPoint: path.join(runtimeRoot, 'src', 'index.jsx'),
  outDir: cacheDir,
  publicDir: workRoot,
  webpackOverride: (config) => config,
});
const composition = await selectComposition({
  serveUrl,
  id: 'XiaomeiVideo',
  inputProps,
  browserExecutable,
});

await renderMedia({
  composition,
  serveUrl,
  codec: 'h264',
  outputLocation: outputPath,
  inputProps,
  browserExecutable,
  muted: !audioRequested,
  chromiumOptions: {enableMultiProcessOnLinux: true},
  onProgress: ({progress}) => {
    const percent = Math.round(progress * 100);
    if (percent % 5 === 0) process.stderr.write(`[xiaomei-video] ${percent}%\n`);
  },
});

console.log(JSON.stringify({
  ok: true,
  outputPath,
  compositionId: composition.id,
  durationInFrames: composition.durationInFrames,
  fps: composition.fps,
  width: composition.width,
  height: composition.height,
  audioRequested,
}));

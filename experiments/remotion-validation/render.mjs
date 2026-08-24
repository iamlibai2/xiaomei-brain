import fs from 'node:fs/promises';
import path from 'node:path';
import process from 'node:process';
import {fileURLToPath} from 'node:url';
import {bundle} from '@remotion/bundler';
import {renderMedia, selectComposition} from '@remotion/renderer';

const root = path.dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const valueAfter = (flag, fallback) => {
  const index = args.indexOf(flag);
  return index >= 0 && args[index + 1] ? args[index + 1] : fallback;
};

const specPath = path.resolve(root, valueAfter('--spec', 'spec.example.json'));
const outputPath = path.resolve(root, valueAfter('--output', '../../examples/output/remotion-validation.mp4'));
const inputProps = JSON.parse(await fs.readFile(specPath, 'utf8'));

await fs.mkdir(path.dirname(outputPath), {recursive: true});
console.log(`[remotion-validation] bundling ${path.join(root, 'src/index.jsx')}`);
const serveUrl = await bundle({
  entryPoint: path.join(root, 'src/index.jsx'),
  outDir: path.join(root, '.remotion-cache'),
  webpackOverride: (config) => config,
});

const composition = await selectComposition({
  serveUrl,
  id: 'EnterprisePromo',
  inputProps,
});

console.log(`[remotion-validation] rendering ${composition.durationInFrames} frames to ${outputPath}`);
await renderMedia({
  composition,
  serveUrl,
  codec: 'h264',
  outputLocation: outputPath,
  inputProps,
  chromiumOptions: {enableMultiProcessOnLinux: true},
  onProgress: ({progress}) => {
    const percent = Math.round(progress * 100);
    if (percent % 10 === 0) process.stdout.write(`\r[remotion-validation] ${percent}%`);
  },
});
process.stdout.write('\n');
console.log(JSON.stringify({ok: true, outputPath, composition: composition.id}, null, 2));

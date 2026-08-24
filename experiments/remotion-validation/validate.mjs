import fs from 'node:fs/promises';
import path from 'node:path';
import process from 'node:process';
import {execFileSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';

const root = path.dirname(fileURLToPath(import.meta.url));
const target = path.resolve(root, process.argv[2] ?? '../../examples/output/remotion-validation.mp4');
const stat = await fs.stat(target);
if (stat.size < 10_000) throw new Error(`Rendered file is unexpectedly small: ${stat.size} bytes`);
const probe = JSON.parse(execFileSync('ffprobe', [
  '-v', 'error',
  '-show_entries', 'format=duration:stream=codec_type,codec_name,width,height,r_frame_rate',
  '-of', 'json',
  target,
], {encoding: 'utf8'}));
const video = probe.streams.find((stream) => stream.codec_type === 'video');
if (!video) throw new Error('Rendered file has no video stream');
if (video.codec_name !== 'h264') throw new Error(`Expected H.264, received ${video.codec_name}`);
if (video.width !== 1280 || video.height !== 720) {
  throw new Error(`Expected 1280x720, received ${video.width}x${video.height}`);
}
const duration = Number(probe.format.duration);
if (!Number.isFinite(duration) || duration < 5.8 || duration > 6.3) {
  throw new Error(`Expected about 6 seconds, received ${probe.format.duration}`);
}
console.log(JSON.stringify({
  ok: true,
  path: target,
  bytes: stat.size,
  codec: video.codec_name,
  resolution: `${video.width}x${video.height}`,
  frameRate: video.r_frame_rate,
  duration,
}, null, 2));

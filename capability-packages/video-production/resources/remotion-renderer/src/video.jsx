import React from 'react';
import {
  AbsoluteFill,
  Audio,
  Img,
  interpolate,
  Sequence,
  spring,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
  Video,
} from 'remotion';

const fontFamily = '"Microsoft YaHei UI", "PingFang SC", "Noto Sans CJK SC", sans-serif';
const clamp = {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'};

const MediaLayer = ({scene}) => {
  if (!scene.assetPath) return null;
  const common = {
    position: 'absolute', inset: 0, width: '100%', height: '100%',
    objectFit: scene.fit || 'cover',
  };
  if (scene.type === 'video') {
    return <Video src={staticFile(scene.assetPath)} style={common} volume={Number(scene.volume ?? 1)} />;
  }
  return <Img src={staticFile(scene.assetPath)} style={common} />;
};

const Scene = ({scene, theme}) => {
  const frame = useCurrentFrame();
  const {fps, durationInFrames} = useVideoConfig();
  const enter = spring({frame, fps, config: {damping: 18, stiffness: 95}});
  const fadeOut = interpolate(frame, [Math.max(0, durationInFrames - 12), durationInFrames], [1, 0], clamp);
  const opacity = Math.min(enter, fadeOut);
  const lift = interpolate(enter, [0, 1], [44, 0]);
  const mediaScale = interpolate(frame, [0, durationInFrames], [1.02, 1.08], clamp);
  const background = scene.backgroundColor || theme.backgroundColor;
  const accent = scene.accentColor || theme.accentColor;
  const foreground = scene.textColor || theme.textColor;
  const align = scene.align === 'center' ? 'center' : 'flex-start';
  const textAlign = scene.align === 'center' ? 'center' : 'left';
  const overlay = scene.assetPath ? Number(scene.overlay ?? 0.46) : 0;

  return (
    <AbsoluteFill style={{background, color: foreground, fontFamily, overflow: 'hidden'}}>
      {scene.assetPath && (
        <div style={{position: 'absolute', inset: -18, transform: `scale(${mediaScale})`}}>
          <MediaLayer scene={scene} />
        </div>
      )}
      {overlay > 0 && <AbsoluteFill style={{background: `rgba(4, 12, 9, ${overlay})`}} />}
      <div style={{position: 'absolute', inset: 0, opacity: 0.12, backgroundImage: `linear-gradient(${accent}55 1px, transparent 1px), linear-gradient(90deg, ${accent}55 1px, transparent 1px)`, backgroundSize: '72px 72px'}} />
      <AbsoluteFill style={{padding: '8% 8.5%', justifyContent: 'center', alignItems: align}}>
        <div style={{maxWidth: scene.maxTextWidth || '82%', opacity, transform: `translateY(${lift}px)`, textAlign}}>
          {scene.eyebrow && <div style={{fontSize: 24, color: accent, fontWeight: 750, letterSpacing: 5, marginBottom: 24}}>{scene.eyebrow}</div>}
          {scene.title && <div style={{fontSize: Number(scene.titleSize || 68), lineHeight: 1.14, fontWeight: 820, whiteSpace: 'pre-wrap'}}>{scene.title}</div>}
          {scene.text && <div style={{fontSize: Number(scene.textSize || 30), lineHeight: 1.55, color: scene.mutedTextColor || '#bfd0c9', marginTop: 28, whiteSpace: 'pre-wrap'}}>{scene.text}</div>}
          {Array.isArray(scene.metrics) && scene.metrics.length > 0 && (
            <div style={{display: 'flex', gap: 24, marginTop: 52, width: '100%'}}>
              {scene.metrics.map((metric, index) => {
                const progress = spring({frame: frame - index * 6, fps, config: {damping: 20}});
                const value = Math.round(interpolate(progress, [0, 1], [0, Number(metric.value || 0)], clamp));
                return <div key={`${metric.label}-${index}`} style={{flex: 1, minWidth: 180, padding: '28px 30px', border: `1px solid ${accent}55`, borderRadius: 18, background: 'rgba(8, 24, 18, .78)'}}>
                  <div style={{fontSize: 22, color: '#aec2ba'}}>{metric.label}</div>
                  <div style={{fontSize: 58, fontWeight: 820, marginTop: 16}}>{value}<span style={{fontSize: 25, color: accent}}>{metric.suffix || ''}</span></div>
                </div>;
              })}
            </div>
          )}
        </div>
      </AbsoluteFill>
      {scene.caption && <div style={{position: 'absolute', left: '10%', right: '10%', bottom: '7%', textAlign: 'center', color: '#fff', fontSize: 30, fontWeight: 650, textShadow: '0 2px 12px #000'}}>{scene.caption}</div>}
    </AbsoluteFill>
  );
};

export const XiaomeiVideo = (props) => {
  const fps = Number(props.fps || 30);
  let from = 0;
  const theme = {
    backgroundColor: props.backgroundColor || '#0b1512',
    textColor: props.textColor || '#f5fbf8',
    accentColor: props.accentColor || '#39d39f',
  };
  return (
    <AbsoluteFill>
      {(props.scenes || []).map((scene, index) => {
        const durationInFrames = Math.max(1, Math.round(Number(scene.duration || 1) * fps));
        const start = from;
        from += durationInFrames;
        return <Sequence key={scene.id || index} from={start} durationInFrames={durationInFrames} premountFor={Math.min(fps, durationInFrames)}><Scene scene={scene} theme={theme} /></Sequence>;
      })}
      {props.narrationPath && <Audio src={staticFile(props.narrationPath)} volume={Number(props.narrationVolume ?? 1)} />}
      {props.musicPath && <Audio src={staticFile(props.musicPath)} volume={Number(props.musicVolume ?? 0.18)} loop />}
    </AbsoluteFill>
  );
};

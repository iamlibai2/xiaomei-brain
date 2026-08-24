import React from 'react';
import {
  AbsoluteFill,
  Easing,
  interpolate,
  Sequence,
  spring,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';

const fontFamily = '"Microsoft YaHei UI", "PingFang SC", sans-serif';

const Hero = ({brand, headline, subheadline, accentColor}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const enter = spring({frame, fps, config: {damping: 18, stiffness: 95}});
  const y = interpolate(enter, [0, 1], [46, 0]);
  const lineWidth = interpolate(frame, [8, 38], [0, 460], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.out(Easing.cubic),
  });

  return (
    <AbsoluteFill style={{padding: '72px 86px', fontFamily}}>
      <div style={{color: accentColor, fontSize: 24, fontWeight: 700, letterSpacing: 6}}>{brand}</div>
      <div style={{marginTop: 118, opacity: enter, transform: `translateY(${y}px)`}}>
        <div style={{color: '#f4fbf8', fontSize: 64, lineHeight: 1.16, fontWeight: 800, maxWidth: 980}}>
          {headline}
        </div>
        <div style={{width: lineWidth, height: 5, borderRadius: 8, background: accentColor, marginTop: 28}} />
        <div style={{color: '#a7bdb4', fontSize: 27, marginTop: 30, letterSpacing: 1}}>{subheadline}</div>
      </div>
    </AbsoluteFill>
  );
};

const Metrics = ({metrics, accentColor}) => {
  const frame = useCurrentFrame();
  return (
    <AbsoluteFill style={{padding: '88px 96px', fontFamily}}>
      <div style={{color: '#f4fbf8', fontSize: 38, fontWeight: 750}}>确定性合成，不牺牲 Agent 的灵活性</div>
      <div style={{display: 'flex', gap: 28, marginTop: 62}}>
        {metrics.map((metric, index) => {
          const progress = spring({frame: frame - index * 7, fps: 30, config: {damping: 20}});
          const value = Math.round(interpolate(progress, [0, 1], [0, metric.value]));
          return (
            <div key={metric.label} style={{flex: 1, padding: '30px 28px', border: '1px solid #254239', borderRadius: 18, background: '#10211b'}}>
              <div style={{color: '#9fb4ac', fontSize: 22}}>{metric.label}</div>
              <div style={{color: '#f4fbf8', fontSize: 58, fontWeight: 800, marginTop: 20}}>{value}<span style={{fontSize: 25, color: accentColor}}>%</span></div>
              <div style={{height: 8, background: '#1d342c', borderRadius: 10, marginTop: 30, overflow: 'hidden'}}>
                <div style={{width: `${value}%`, height: '100%', background: accentColor, borderRadius: 10}} />
              </div>
            </div>
          );
        })}
      </div>
    </AbsoluteFill>
  );
};

const Closing = ({brand, closing, accentColor}) => {
  const frame = useCurrentFrame();
  const opacity = interpolate(frame, [0, 18], [0, 1], {extrapolateRight: 'clamp'});
  const scale = interpolate(frame, [0, 30], [0.94, 1], {extrapolateRight: 'clamp', easing: Easing.out(Easing.cubic)});
  return (
    <AbsoluteFill style={{justifyContent: 'center', alignItems: 'center', fontFamily, opacity, transform: `scale(${scale})`}}>
      <div style={{color: accentColor, fontSize: 25, fontWeight: 700, letterSpacing: 8}}>{brand}</div>
      <div style={{color: '#f4fbf8', fontSize: 52, fontWeight: 800, marginTop: 30}}>{closing}</div>
      <div style={{color: '#89a298', fontSize: 22, marginTop: 26}}>XIAOMEI · AGENT-NATIVE PRODUCTION</div>
    </AbsoluteFill>
  );
};

export const EnterprisePromo = (props) => {
  const frame = useCurrentFrame();
  const {durationInFrames} = useVideoConfig();
  const glowX = interpolate(frame, [0, durationInFrames], [-160, 1160]);
  return (
    <AbsoluteFill style={{background: props.backgroundColor, overflow: 'hidden'}}>
      <div style={{position: 'absolute', width: 520, height: 520, left: glowX, top: -190, borderRadius: '50%', background: props.accentColor, opacity: 0.09, filter: 'blur(80px)'}} />
      <div style={{position: 'absolute', inset: 0, opacity: 0.12, backgroundImage: 'linear-gradient(#315247 1px, transparent 1px), linear-gradient(90deg, #315247 1px, transparent 1px)', backgroundSize: '64px 64px'}} />
      <Sequence from={0} durationInFrames={70} premountFor={20}>
        <Hero {...props} />
      </Sequence>
      <Sequence from={62} durationInFrames={78} premountFor={20}>
        <Metrics {...props} />
      </Sequence>
      <Sequence from={132} premountFor={20}>
        <Closing {...props} />
      </Sequence>
    </AbsoluteFill>
  );
};

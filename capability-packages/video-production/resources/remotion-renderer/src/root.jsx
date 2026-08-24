import React from 'react';
import {Composition} from 'remotion';
import {XiaomeiVideo} from './video.jsx';

const defaultProps = {
  schemaVersion: 1,
  width: 1920,
  height: 1080,
  fps: 30,
  backgroundColor: '#0b1512',
  textColor: '#f5fbf8',
  accentColor: '#39d39f',
  scenes: [{id: 'scene-001', type: 'title', duration: 3, title: '小美视频'}],
};

export const XiaomeiVideoRoot = () => (
  <Composition
    id="XiaomeiVideo"
    component={XiaomeiVideo}
    width={1920}
    height={1080}
    fps={30}
    durationInFrames={90}
    defaultProps={defaultProps}
    calculateMetadata={({props}) => {
      const fps = Number(props.fps || 30);
      const scenes = Array.isArray(props.scenes) ? props.scenes : [];
      const duration = scenes.reduce((sum, scene) => sum + Number(scene.duration || 0), 0);
      return {
        width: Number(props.width || 1920),
        height: Number(props.height || 1080),
        fps,
        durationInFrames: Math.max(1, Math.round(duration * fps)),
        props,
      };
    }}
  />
);

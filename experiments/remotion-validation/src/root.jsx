import React from 'react';
import {Composition} from 'remotion';
import {EnterprisePromo} from './video.jsx';

const defaultProps = {
  brand: '小美',
  headline: '让企业内容生产真正流动起来',
  subheadline: 'Agent 负责理解与编排，Remotion 负责确定性合成',
  accentColor: '#38d39f',
  backgroundColor: '#091310',
  durationSeconds: 6,
  metrics: [
    {label: '结构化编排', value: 92},
    {label: '品牌一致性', value: 86},
    {label: '批量生产', value: 78},
  ],
  closing: '从一句需求，到一支可交付的视频',
};

export const RemotionRoot = () => (
  <Composition
    id="EnterprisePromo"
    component={EnterprisePromo}
    width={1280}
    height={720}
    fps={30}
    durationInFrames={180}
    defaultProps={defaultProps}
    calculateMetadata={({props}) => ({
      durationInFrames: Math.max(90, Math.round((props.durationSeconds ?? 6) * 30)),
      props,
    })}
  />
);

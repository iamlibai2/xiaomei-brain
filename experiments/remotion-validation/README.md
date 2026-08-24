# Remotion technical validation

This isolated spike validates the path Xiaomei needs without modifying Agent,
Gateway, Desktop, or the production capability system:

`JSON video spec -> Remotion composition -> local H.264 MP4 -> existing artifact path`

## Run

```powershell
cd experiments/remotion-validation
npm install --cache ../../.npm-cache
npm run render
npm run validate
```

Override the structured input and output path:

```powershell
npm run render -- --spec spec.example.json --output ../../examples/output/custom.mp4
```

The example intentionally contains no network assets, AI generation, account
configuration, or Xiaomei runtime integration. It only proves deterministic,
data-driven local rendering. Remotion licensing must be resolved separately
before this becomes a production runtime.

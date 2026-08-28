# Declarative bound liquid

[中文](README.zh-CN.md)

This example uses `fastsim-plugin-liquid`; no Python application code is required.
The configured reservoir belongs to `objects.kettle`, and its outlet follows the
object's world pose. The object starts tilted, so the gravity-pour trigger opens
automatically and stops when the reservoir is empty.

```bash
fastsim run run.yaml
```

The liquid particle pool is separate from planning geometry. It is neither cooked
as collision geometry nor returned by `scene.geometry`.

# Biodome Core

Build and operate environments defined in a project's `.biodome/` directory.
Requires Node.js 22 or newer.

```sh
npm install @kotarcreative/biodome-core
```

```js
import { buildTargetPlan } from "@kotarcreative/biodome-core";

const plan = await buildTargetPlan(process.cwd(), "local");
```

See the [API reference](https://github.com/kotarCreative/biodome/blob/main/docs/api.md)
for environment operations, configuration and recipes.

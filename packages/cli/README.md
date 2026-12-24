# Biodome CLI

Create and run a development environment from a project directory with Node.js
22 or newer and Docker Compose:

```sh
npx @kotarcreative/biodome init
npx @kotarcreative/biodome build local
npx @kotarcreative/biodome up local
npx @kotarcreative/biodome shell local
npx @kotarcreative/biodome down local
```

See the [documentation](https://github.com/kotarCreative/biodome/blob/main/docs/index.md)
for more targets and configuration options. For programmatic use, install
`@kotarcreative/biodome-core`. This package continues to export the existing
library, app and computer-use recipe entry points.

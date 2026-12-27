# Biodome CLI

Create and run a development environment from a project directory with Node.js
22 or newer and Docker Compose:

```sh
npx @kotarcreative/biodome init
npx @kotarcreative/biodome doctor
npx @kotarcreative/biodome build
npx @kotarcreative/biodome up
npx @kotarcreative/biodome shell
npx @kotarcreative/biodome down
```

If a check fails, run `npx @kotarcreative/biodome doctor --fix` in your
terminal to review suggested repairs before applying them.

See the [documentation](https://github.com/kotarCreative/biodome/blob/main/docs/index.md)
for more targets and configuration options. For programmatic use, install
`@kotarcreative/biodome-core`. This package continues to export the existing
library, app and computer-use recipe entry points.

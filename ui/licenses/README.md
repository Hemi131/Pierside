# Licence texts the npm packages don't ship

`vite.config.ts` writes every bundled package's licence into `build/third-party-licenses.txt`. A package whose npm tarball has no licence file gets the text from here (`<name with / as __>.txt`), and the build fails if neither exists.

- `@cfworker__json-schema.txt`: `LICENSE.md` of https://github.com/cfworker/cfworker (the package's repository).

Apache-2.0 packages without their own file (`@docker/extension-api-client`) point to Pierside's `LICENSE`, which is the same licence text.

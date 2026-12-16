# Vendored frontend libraries

No build step and no CDN at runtime: libraries are copied here at a pinned version.

| File | Library | Version | Source | License |
|---|---|---|---|---|
| `alpine-3.14.9.min.js` | Alpine.js | 3.14.9 | `https://registry.npmjs.org/alpinejs/-/alpinejs-3.14.9.tgz` → `package/dist/cdn.min.js` | MIT (`license` in its package.json; the npm package ships no LICENSE file. Copyright © Caleb Porzio and contributors) |

Verification (2026-12-16): the tarball matched the npm registry integrity
`sha512-gqSOhTEyryU9FhviNqiHBHzgjkvtukq9tevew29fTj+ofZtfsYriw4zPirHHOAy9bw8QoL3WGhyk7QqCh5AYlw==`.
SHA-256 of `alpine-3.14.9.min.js`: `3ed1eed252488921df65e363d6715deb04d7f92aaedb9e52199fdf73cb1e0ad3`.

To upgrade: download the new tarball from the registry, compare its sha512 with
`dist.integrity` from `https://registry.npmjs.org/alpinejs/<version>`, copy
`package/dist/cdn.min.js`, update this table and the `<script>` tag in `index.html`.

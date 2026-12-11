# Vendored browser libraries

Served from this app instead of a CDN, so the page that flashes firmware does
not depend on (or trust) a third-party host. Both were taken from the npm
registry and checked against the registry's published sha512 integrity.

| Library | Version | Files | Change |
|---|---|---|---|
| [crypto-js](https://www.npmjs.com/package/crypto-js) | 4.1.1 | `core.js`, `md5.js` | none |
| [esptool-js](https://www.npmjs.com/package/esptool-js) | 0.4.3 | `bundle.js` | its one Node `Buffer` call, `Buffer.from(A,"base64").toString("binary")`, replaced with the browser equivalent `atob(A)` |

To update: download the new version from npm, check its integrity, and apply
the same change to `bundle.js` if it still uses `Buffer`.

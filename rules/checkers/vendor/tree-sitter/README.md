# Where these files come from

Unmodified copies, fetched on 2026-12-24. `web-tree-sitter.mjs` only has a new name. All are under the MIT licence.

| File | Source | SHA-256 |
|---|---|---|
| `web-tree-sitter.mjs` | npm `web-tree-sitter` 0.27.3, `web-tree-sitter.js` | `033651f5f3b57e7690cdb9202b0b5dd8869f2d1defb3a8a81c4664ac04f08daf` |
| `web-tree-sitter.wasm` | npm `web-tree-sitter` 0.27.3 | `b64cf74c14a04c90fd4fc8a343632fd25a29ef9d91ae0ada0fe3eaf80cdcd658` |
| `tree-sitter-dart_orchard.wasm` | npm `tree-sitter-dart-orchard` 0.7.1 | `f6d499af964c3bafdc5897f0dcd50e8e4d7daab06bb9b511dc9436adaac46d05` |
| `tree-sitter-swift.wasm` | GitHub release 0.7.3 of `alex-pinkus/tree-sitter-swift` | `0258a7ef17303a8079ffe0748b3583d59656b5c3e8653fca7b6451b3e6689eb2` |
| `tree-sitter-bash.wasm` | npm `tree-sitter-bash` 0.25.1 | `8292919c88a0f7d3fb31d0cd0253ca5a9531bc1ede82b0537f2c63dd8abe6a7a` |

WebAssembly files are programs in binary form. They run inside Node without access to files or the network of their own. To check a copy, download the same version and compare: `shasum -a 256 *.wasm *.mjs`.

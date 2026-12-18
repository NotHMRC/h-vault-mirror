#!/bin/sh
# Rebuilds app/setup/tiptap.js, the editor for the setup page's "Visual" intro mode. Needs pnpm and bun.
set -eu
cd "$(dirname "$0")"
pnpm add @tiptap/core@^3 @tiptap/starter-kit@^3 @tiptap/extension-image@^3
v=$(node -p 'require("./node_modules/@tiptap/core/package.json").version')
bun build entry.js --minify --format=iife --outfile=tiptap.tmp.js
{ printf '/*! Tiptap %s (https://tiptap.dev) and ProseMirror (https://prosemirror.net), both MIT licence. Rebuild: tools/tiptap/build.sh */\n' "$v"; cat tiptap.tmp.js; } > ../../app/setup/tiptap.js
rm tiptap.tmp.js

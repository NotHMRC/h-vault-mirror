// Tiptap (MIT, https://tiptap.dev) for the h-vault-mirror setup page. Built with: bun build entry.js --minify
import { Editor } from "@tiptap/core";
import StarterKit from "@tiptap/starter-kit";
import Image from "@tiptap/extension-image";
window.HvmEditor = (element, content) => new Editor({
  element, content,
  extensions: [StarterKit.configure({ link: { openOnClick: false } }), Image],
});

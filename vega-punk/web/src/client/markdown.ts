import MarkdownIt from "markdown-it";
import hljs from "highlight.js/lib/core";
import bash from "highlight.js/lib/languages/bash";
import python from "highlight.js/lib/languages/python";
import typescript from "highlight.js/lib/languages/typescript";
import javascript from "highlight.js/lib/languages/javascript";
import rust from "highlight.js/lib/languages/rust";
import json from "highlight.js/lib/languages/json";
import css from "highlight.js/lib/languages/css";
import xml from "highlight.js/lib/languages/xml";

for (const [name, language] of Object.entries({ bash, python, typescript, javascript, rust, json, css, xml }))
  hljs.registerLanguage(name, language);

// Only the parser and its escaped, class-based highlighter can produce markup.
const md = new MarkdownIt({
  html: false,
  highlight(code, language) {
    if (!language || !hljs.getLanguage(language) || code.length > 32000) return "";
    return hljs.highlight(code, { language, ignoreIllegals: true }).value;
  },
}).disable("image");
md.validateLink = url => /^https?:\/\//i.test(url);
md.renderer.rules.link_open = (tokens, i, options, _env, self) => {
  tokens[i]!.attrSet("target", "_blank");
  tokens[i]!.attrSet("rel", "noopener noreferrer");
  return self.renderToken(tokens, i, options);
};
export function markdown(source: string) {
  return md.render(source);
}

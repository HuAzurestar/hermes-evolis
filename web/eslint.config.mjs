import js from "@eslint/js";
import a11y from "eslint-plugin-jsx-a11y";
import react from "eslint-plugin-react";
import hooks from "eslint-plugin-react-hooks";
import tseslint from "typescript-eslint";

const source = ["src/**/*.{ts,tsx}"];
const restricted = [
  { selector: "JSXAttribute[name.name='dangerouslySetInnerHTML']", message: "Render strings as text; no raw HTML." },
  { selector: "Property[key.name='dangerouslySetInnerHTML'], Property[key.value='dangerouslySetInnerHTML']", message: "No raw HTML props." },
  { selector: "MemberExpression[property.name=/^(innerHTML|outerHTML|insertAdjacentHTML|write|writeln)$/], MemberExpression[property.value=/^(innerHTML|outerHTML|insertAdjacentHTML|write|writeln)$/]", message: "No HTML sinks or document writes." },
  { selector: "Identifier[name=/^(eval|Function|localStorage)$/]", message: "No dynamic code or localStorage in the Dashboard." },
  { selector: "MemberExpression[property.value=/^(eval|Function|localStorage)$/]", message: "No dynamic code or localStorage in the Dashboard." },
  { selector: "Literal[value=/^\\s*javascript:/i], TemplateElement[value.raw=/^\\s*javascript:/i]", message: "No javascript: URLs." },
  { selector: "ImportDeclaration[source.value='rehype-raw']", message: "Do not render raw HTML in Markdown." },
  { selector: "ImportSpecifier[imported.name=/^(render|hydrate|findDOMNode|unmountComponentAtNode|createFactory)$/]:matches(ImportDeclaration[source.value=/^react(-dom)?$/] *)", message: "Use current React APIs." },
  { selector: "MemberExpression[object.name=/^(React|ReactDOM)$/][property.name=/^(render|hydrate|findDOMNode|unmountComponentAtNode|createFactory)$/]", message: "Use current React APIs." },
];

export default tseslint.config(
  { ignores: ["src/generated/**", "vite.config.ts"] },
  {
    files: source,
    ignores: ["**/*.{test,spec}.{ts,tsx}", "**/{__tests__,tests}/**"],
    rules: { "max-lines": ["error", { max: 500 }] },
  },
  // Existing oversized files: tighten these exact ceilings as the files shrink.
  { files: ["src/api/client.ts"], rules: { "max-lines": ["error", { max: 528 }] } },
  { files: ["src/pages/Trace.tsx"], rules: { "max-lines": ["error", { max: 552 }] } },
  {
    files: source,
    extends: [js.configs.recommended, ...tseslint.configs.strictTypeChecked, react.configs.flat.recommended, react.configs.flat["jsx-runtime"], a11y.flatConfigs.recommended],
    plugins: { "react-hooks": hooks },
    languageOptions: { parserOptions: { projectService: true, tsconfigRootDir: import.meta.dirname } },
    settings: { react: { version: "detect" } },
    rules: {
      ...hooks.configs.recommended.rules,
      "react-hooks/exhaustive-deps": "error",
      "react/prop-types": "off",
      "react/no-array-index-key": "error",
      "@typescript-eslint/restrict-template-expressions": ["error", { allowNumber: true }],
      "react/no-unstable-nested-components": "error",
      "react/jsx-no-target-blank": ["error", { enforceDynamicLinks: "always", warnOnSpreadAttributes: true }],
      "no-restricted-syntax": ["error", ...restricted],
    },
  },
  {
    files: source,
    ignores: ["src/api/**"],
    rules: {
      "no-restricted-syntax": ["error", ...restricted,
        { selector: "Identifier[name=/^(fetch|EventSource)$/], MemberExpression[property.value=/^(fetch|EventSource)$/]", message: "HTTP and SSE belong in src/api/." },
      ],
    },
  },
);

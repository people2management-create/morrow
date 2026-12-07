import React from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

const components = {
  table({ children }) {
    return React.createElement(
      "div",
      {
        className: "markdown-table-scroll",
        role: "region",
        "aria-label": "가로로 스크롤할 수 있는 표",
        tabIndex: 0,
      },
      React.createElement("table", null, children),
    );
  },
};

export default function MarkdownMessage({ content }) {
  return React.createElement(ReactMarkdown, {
    remarkPlugins: [remarkGfm],
    components,
    children: content,
  });
}

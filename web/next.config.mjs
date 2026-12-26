// Exported as static files and served by the control plane at /ui, so there is no Node server to run.
export default { output: "export", basePath: "/ui", trailingSlash: true, devIndicators: false };

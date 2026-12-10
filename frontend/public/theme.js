let theme;
try { theme = localStorage.getItem("fulcrum.theme"); } catch {}
document.documentElement.dataset.theme = theme === "dark" || theme === "light"
  ? theme : matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";

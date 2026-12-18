/** @type {import('tailwindcss').Config} */
module.exports = {
  content: ["./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        paper: "#f6f7f9", ink: "#111827", rule: "#e2e5ea", muted: "#6b7280", accent: "#2563eb",
        ok: "#15803d", warn: "#b45309", bad: "#b91c1c",
      },
      fontFamily: {
        sans: ["Inter", "Segoe UI", "system-ui", "-apple-system", "Helvetica Neue", "Arial", "sans-serif"],
        mono: ["Consolas", "ui-monospace", "Menlo", "monospace"],
      },
      fontSize: { base: ["15px", "22px"] },
    },
  },
  plugins: [],
};

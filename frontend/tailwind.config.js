/** @type {import('tailwindcss').Config} */
export default {
  darkMode: 'class',
  content: ['./index.html', './src/**/*.{js,jsx}'],
  theme: {
    extend: {
      colors: {
        ascen: {
          blue: '#3b82f6',
          sky: '#e0f2fe',
          purple: '#7c3aed',
          lavender: '#ede9fe',
        },
      },
      fontFamily: {
        sans: ['Inter', 'system-ui', '-apple-system', 'Segoe UI', 'sans-serif'],
      },
      boxShadow: {
        soft: '0 10px 30px -12px rgba(59, 130, 246, 0.16)',
        card: '0 4px 20px -6px rgba(15, 23, 42, 0.08)',
      },
    },
  },
  plugins: [],
};

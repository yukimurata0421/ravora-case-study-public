export default {
  build: {
    target: 'es2022',
    rollupOptions: {
      input: 'src/program.ts',
      output: { inlineDynamicImports: true, entryFileNames: 'ray-v2.js' }
    }
  }
};

import type { NextConfig } from "next";

const config: NextConfig = {
  // A self-contained server in .next/standalone, so the host needs only Node.
  output: "standalone",
  outputFileTracingRoot: import.meta.dirname,
  turbopack: { root: import.meta.dirname },
  poweredByHeader: false,
  reactStrictMode: true,
};

export default config;

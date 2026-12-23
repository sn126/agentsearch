import path from "node:path";
import type { NextConfig } from "next";
import { normaliseBasePath } from "./lib/basePath";

// Path prefix (https://host/agentsearch), fixed at build time; "" = the root of the origin. See lib/basePath.ts.
const basePath = normaliseBasePath(process.env.AS_WEB_BASE_PATH);

const nextConfig: NextConfig = {
  basePath,
  env: { NEXT_PUBLIC_BASE_PATH: basePath },
  // dev mode behind a public hostname: let the public hostname load dev resources and HMR
  allowedDevOrigins: process.env.AS_DEV_ORIGINS ? process.env.AS_DEV_ORIGINS.split(",") : undefined,
  /* config options here */
  // Production image (deploy/prod/web.Dockerfile) sets AS_WEB_STANDALONE=1: self-contained server.js output.
  ...(process.env.AS_WEB_STANDALONE === "1" ? { output: "standalone" as const } : {}),
  // `/` is the public project site; the sign-in page lives at `/signin` (`/signin?workspace=acme` is the SSO link).
  cacheComponents: true,
  partialPrefetching: true,
  turbopack: {
    // Pin the root: a stray lockfile in a parent directory would otherwise be picked up.
    root: path.join(__dirname),
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;

import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  poweredByHeader: false,
  // slow local image models (e.g. Z-Image Turbo, ~1.5 min) go through this proxy when Caddy is not in front
  experimental: { proxyTimeout: 240_000 },
  async rewrites() {
    const backend = process.env.API_PROXY_TARGET || "http://127.0.0.1:8000";
    return [{ source: "/api/:path*", destination: `${backend}/api/:path*` }];
  },
};

export default nextConfig;

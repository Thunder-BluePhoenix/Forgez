import type { MetadataRoute } from "next";

/** Lets a phone keep the dashboard on its home screen. */
export default function manifest(): MetadataRoute.Manifest {
  return {
    name: "ForgeZ",
    short_name: "ForgeZ",
    start_url: "/",
    display: "standalone",
    background_color: "#dfe7e2",
    theme_color: "#17523f",
    icons: [{ src: "/icon.svg", sizes: "any", type: "image/svg+xml", purpose: "any" }],
  };
}

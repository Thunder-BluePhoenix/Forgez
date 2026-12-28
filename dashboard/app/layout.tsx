import "@fontsource-variable/archivo/wdth.css";
import "./globals.css";

import type { Metadata, Viewport } from "next";
import { connection } from "next/server";
import type { ReactNode } from "react";

export const metadata: Metadata = {
  title: { default: "ForgeZ", template: "%s, ForgeZ" },
  robots: { index: false, follow: false },
};

export const viewport: Viewport = {
  themeColor: [
    { media: "(prefers-color-scheme: light)", color: "#17523f" },
    { media: "(prefers-color-scheme: dark)", color: "#15382d" },
  ],
};

export default async function Layout({ children }: { children: ReactNode }) {
  // No page is made ahead of a request, because each response has its own script nonce.
  await connection();
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}

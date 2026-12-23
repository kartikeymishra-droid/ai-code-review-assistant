import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Code review assistant",
  description: "Review runs, findings and developer feedback",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}

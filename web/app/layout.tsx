import "@fontsource-variable/schibsted-grotesk";
import "./globals.css";
import type { ReactNode } from "react";

export const metadata = { title: "Tomato AI console", description: "Teams, budgets, prompts and traces for Tomato's AI gateway" };

export default function Layout({ children }: { children: ReactNode }) {
  return <html lang="en"><body>{children}</body></html>;
}

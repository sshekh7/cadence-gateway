import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

/** Tailwind-aware class merge (shadcn convention — required by MC2 UI components). */
export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}
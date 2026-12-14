// next/link for the desktop page: board paths navigate in place, others load as pages.
import type { AnchorHTMLAttributes, MouseEvent } from "react";
import { isBoardPath, navigate, toBrowser } from "./navigation";

type Props = Omit<AnchorHTMLAttributes<HTMLAnchorElement>, "href"> & { href: string; prefetch?: boolean; scroll?: boolean; replace?: boolean };

export default function Link({ href, prefetch: _prefetch, scroll: _scroll, replace, onClick, ...props }: Props) {
  const target = toBrowser(href);
  const go = (e: MouseEvent<HTMLAnchorElement>) => {
    onClick?.(e);
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || props.target) return;
    if (!isBoardPath(target)) return;
    e.preventDefault();
    navigate(href, replace);
  };
  return <a {...props} href={target} onClick={go} />;
}

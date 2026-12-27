import { useState, type ReactNode } from "react";
import { QRCodeSVG } from "qrcode.react";
import { Check, Copy } from "lucide-react";
import type { PairingInfo } from "../api/client";
import { Card, CardBody, CardHeader, Skeleton, SkeletonLine, Row } from "./ui";

/* Renders inside a Card with header, or bare when `embedded` (e.g. inside
   SpringDialog, which provides its own title/description). */
function Shell({
  embedded,
  title,
  description,
  children,
}: {
  embedded: boolean;
  title: string;
  description: string;
  children: ReactNode;
}) {
  if (embedded) return <div>{children}</div>;
  return (
    <Card>
      <CardHeader title={title} description={description} />
      <CardBody>{children}</CardBody>
    </Card>
  );
}

export function PairingCard({
  info,
  embedded = false,
}: {
  info: PairingInfo | null;
  embedded?: boolean;
}) {
  const [copied, setCopied] = useState<string | null>(null);

  const copy = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(text);
      setTimeout(() => setCopied(null), 1500);
    } catch {
      /* clipboard unavailable */
    }
  };

  if (!info) {
    return (
      <Shell
        embedded={embedded}
        title="Pair Your iPhone"
        description="Scan with the Cadence iOS app, or add the server manually."
      >
        <div className="flex gap-5">
          <Skeleton className="h-[136px] w-[136px] shrink-0 rounded-[10px]" />
          <div className="flex min-w-0 flex-1 flex-col gap-2.5 pt-1">
            <SkeletonLine width="88%" height={11} />
            <SkeletonLine width="72%" height={11} />
            <SkeletonLine width="80%" height={26} />
            <SkeletonLine width="80%" height={26} />
          </div>
        </div>
      </Shell>
    );
  }

  const primaryUrl = info.subsonicUrls[0] ?? `http://localhost:${info.port}`;

  return (
    <Shell
      embedded={embedded}
      title="Pair Your iPhone"
      description="Scan with the Cadence iOS app, or add a server manually."
    >
      <div className="flex gap-5">
        <div
          className="shrink-0 self-start rounded-[10px] p-2.5"
          style={{ background: "#ffffff" }}
          title={primaryUrl}
        >
          <QRCodeSVG value={primaryUrl} size={116} bgColor="#ffffff" fgColor="#121316" />
        </div>

        <div className="min-w-0 flex-1">
          <p className="t-footnote" style={{ color: "var(--label-2)" }}>
            Username{" "}
            <span className="font-medium" style={{ color: "var(--label)" }}>
              {info.username}
            </span>{" "}
            · use your server password. Click any address to copy.
          </p>
          <div className="mt-1.5">
            {info.subsonicUrls.slice(0, 3).map((url, i) => (
              <Row
                key={url}
                first={i === 0}
                label={url}
                onClick={() => copy(url)}
                value={
                  copied === url ? (
                    <Check size={13} style={{ color: "var(--sys-green)" }} />
                  ) : (
                    <Copy size={13} style={{ color: "var(--label-3)" }} />
                  )
                }
              />
            ))}
            {info.tailscale?.available && info.tailscale.dnsName && (
              <Row
                label={`https://${info.tailscale.dnsName}`}
                hint="Tailscale HTTPS"
                onClick={() => copy(`https://${info.tailscale.dnsName}`)}
                value={
                  copied === `https://${info.tailscale.dnsName}` ? (
                    <Check size={13} style={{ color: "var(--sys-green)" }} />
                  ) : (
                    <Copy size={13} style={{ color: "var(--label-3)" }} />
                  )
                }
              />
            )}
          </div>
        </div>
      </div>
    </Shell>
  );
}
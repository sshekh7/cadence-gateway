import { useEffect, useState } from "react";
import { api, type PairingInfo } from "../api/client";
import { PairingCard } from "./PairingCard";
import SpringDialog from "./ui/spring-dialog";

/** Modal wrapper around PairingCard, triggered from the sidebar footer. */
export function PairingModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [info, setInfo] = useState<PairingInfo | null>(null);

  useEffect(() => {
    if (!open) return;
    api.pairing().then(setInfo).catch(() => setInfo(null));
  }, [open]);

  return (
    <SpringDialog
      open={open}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
      title="Pair Your iPhone"
      description="Scan with the Cadence iOS app, or add the server manually."
      className="w-[560px] max-w-full rounded-[14px]"
    >
      <PairingCard info={info} embedded />
    </SpringDialog>
  );
}
import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import { restartDaemon } from "../api/client.js";
import { buttonClass } from "./readViews.js";

interface Props {
  profile: string;
  csrf: string;
}

export function DaemonRestart({ profile, csrf }: Props) {
  const [confirm, setConfirm] = useState(false);
  const restart = useMutation({
    retry: false,
    mutationFn: () => restartDaemon(profile, csrf),
    onSettled: () => {
      setConfirm(false);
    },
  });
  return (
    <div className="space-y-2">
      {!confirm && !restart.isSuccess && (
        <button
          className={buttonClass}
          type="button"
          onClick={() => {
            setConfirm(true);
          }}
        >
          Request daemon restart
        </button>
      )}
      {confirm && (
        <div className="space-y-2">
          <p>
            Restart the daemon for Profile {profile}? This may interrupt local
            work.
          </p>
          <button
            className={buttonClass}
            type="button"
            disabled={restart.isPending}
            onClick={() => {
              if (!restart.isPending) restart.mutate();
            }}
          >
            Confirm daemon restart
          </button>{" "}
          <button
            className={buttonClass}
            type="button"
            disabled={restart.isPending}
            onClick={() => {
              setConfirm(false);
            }}
          >
            Cancel restart
          </button>
        </div>
      )}
      {restart.isSuccess && (
        <p role="status">
          Restart request accepted. Completion is not confirmed.
        </p>
      )}
      {restart.isError && <p role="alert">{restart.error.message}</p>}
    </div>
  );
}

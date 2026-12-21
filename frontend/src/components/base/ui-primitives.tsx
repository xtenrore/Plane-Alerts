import React, { useEffect, useId, useRef } from "react";
import { Button as AriaButton, Switch as AriaSwitch } from "react-aria-components";
import { twMerge } from "tailwind-merge";
import { AlertTriangle, CheckCircle, XClose } from "@untitledui/icons";

export interface ButtonProps {
  children: React.ReactNode;
  variant?: "primary" | "secondary" | "ghost" | "danger";
  size?: "sm" | "md" | "lg";
  type?: "button" | "submit" | "reset";
  disabled?: boolean;
  className?: string;
  "aria-label"?: string;
  onClick?: () => void;
}

export function Button({
  children,
  variant = "primary",
  size = "md",
  type = "button",
  disabled = false,
  className,
  "aria-label": ariaLabel,
  onClick,
}: ButtonProps) {
  const variants: Record<string, string> = {
    primary:
      "bg-gradient-to-r from-[#7c6cff] to-[#38bdf8] text-[#09090b] font-semibold hover:brightness-110 pressed:brightness-95 shadow-[0_0_24px_-6px_rgba(124,108,255,0.55)]",
    secondary:
      "bg-[#151822] text-[#f4f4f8] border border-[#272c3d] hover:bg-[#1c2030] hover:border-[#3b425c] pressed:bg-[#11131a]",
    ghost:
      "bg-transparent text-[#9aa3b8] hover:text-[#f4f4f8] hover:bg-[#171a24]",
    danger:
      "bg-[#7f1d1d]/80 text-[#fecaca] border border-[#b91c1c]/60 hover:bg-[#991b1b]",
  };
  const sizes: Record<string, string> = {
    sm: "h-8 px-3 text-xs rounded-lg gap-1.5",
    md: "h-10 px-4 text-sm rounded-lg gap-2",
    lg: "h-12 px-5 text-sm rounded-xl gap-2",
  };

  return (
    <AriaButton
      type={type}
      isDisabled={disabled}
      aria-label={ariaLabel}
      onPress={onClick}
      className={twMerge(
        "inline-flex items-center justify-center whitespace-nowrap transition-colors duration-150 cursor-pointer focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#38bdf8] disabled:opacity-45 disabled:cursor-not-allowed",
        variants[variant],
        sizes[size],
        className
      )}
    >
      {children}
    </AriaButton>
  );
}

export function Badge({
  children,
  tone = "neutral",
  className,
}: {
  children: React.ReactNode;
  tone?: "neutral" | "brand" | "success" | "warning" | "danger";
  className?: string;
}) {
  const tones: Record<string, string> = {
    neutral: "bg-[#171a24] text-[#c3cadb] border-[#272c3d]",
    brand: "bg-[#7c6cff]/15 text-[#c7bfff] border-[#7c6cff]/40",
    success: "bg-emerald-500/15 text-emerald-300 border-emerald-500/35",
    warning: "bg-amber-500/15 text-amber-300 border-amber-500/35",
    danger: "bg-rose-500/15 text-rose-300 border-rose-500/35",
  };
  return (
    <span
      className={twMerge(
        "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-medium",
        tones[tone],
        className
      )}
    >
      {children}
    </span>
  );
}

export function ToggleSwitch({
  checked,
  onChange,
  label,
  description,
  disabled = false,
}: {
  checked: boolean;
  onChange: (next: boolean) => void;
  label: string;
  description?: string;
  disabled?: boolean;
}) {
  return (
    <AriaSwitch
      isSelected={checked}
      onChange={onChange}
      isDisabled={disabled}
      className="group flex items-start justify-between gap-4 cursor-pointer select-none data-[disabled]:opacity-50"
    >
      <div className="min-w-0">
        <div className="text-sm font-medium text-[#eef4fb]">{label}</div>
        {description ? <div className="mt-0.5 text-xs text-[#9cb3cc]">{description}</div> : null}
      </div>
      <div className="relative mt-0.5 inline-flex h-6 w-11 shrink-0 items-center rounded-full border border-[#2a3f60] bg-[#132035] transition-colors group-data-[selected]:bg-[#38bdf8] group-data-[selected]:border-[#38bdf8] group-focus-visible:outline-2 group-focus-visible:outline-offset-2 group-focus-visible:outline-[#38bdf8]">
        <span className="inline-block size-4 translate-x-1 rounded-full bg-[#eef4fb] shadow transition-transform group-data-[selected]:translate-x-6 group-data-[selected]:bg-[#04131f]" />
      </div>
    </AriaSwitch>
  );
}

export function Card({
  children,
  className,
  ...rest
}: React.HTMLAttributes<HTMLDivElement> & {
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <div
      {...rest}
      className={twMerge(
        "rounded-2xl border border-[#232736] bg-[#11131a]/95 p-5 shadow-[0_1px_0_0_rgba(255,255,255,0.03)_inset]",
        className
      )}
    >
      {children}
    </div>
  );
}

export function NativeDialog({
  open,
  onClose,
  title,
  subtitle,
  children,
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  subtitle?: string;
  children: React.ReactNode;
}) {
  const ref = useRef<HTMLDialogElement | null>(null);
  const titleId = useId();

  useEffect(() => {
    const dlg = ref.current;
    if (!dlg) return;
    if (open && !dlg.open) {
      dlg.showModal();
    } else if (!open && dlg.open) {
      dlg.close();
    }
  }, [open]);

  return (
    <dialog
      ref={ref}
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
      onClick={(e) => {
        if (e.target === ref.current) onClose();
      }}
      aria-labelledby={titleId}
    >
      <div className="flex items-start justify-between gap-4 border-b border-[#1e2d45] px-6 py-4">
        <div>
          <h2 id={titleId} className="text-lg font-semibold text-[#eef4fb]">
            {title}
          </h2>
          {subtitle ? <p className="mt-1 text-xs text-[#9cb3cc]">{subtitle}</p> : null}
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close dialog"
          className="inline-flex size-8 items-center justify-center rounded-lg text-[#9cb3cc] hover:bg-[#17253d] hover:text-[#eef4fb] cursor-pointer"
        >
          <XClose className="size-4" aria-hidden="true" />
        </button>
      </div>
      <div className="max-h-[75dvh] overflow-y-auto px-6 py-5">{children}</div>
    </dialog>
  );
}

export function ToastBanner({
  toast,
  onDismiss,
}: {
  toast: { id?: number; tone: "success" | "error"; text: string } | null;
  onDismiss: () => void;
}) {
  if (!toast) return null;
  const isSuccess = toast.tone === "success";
  return (
    <div
      role={isSuccess ? "status" : "alert"}
      aria-live={isSuccess ? "polite" : "assertive"}
      data-pa-toast={toast.tone}
      className="fixed right-4 bottom-4 left-4 z-50 flex justify-end pointer-events-none sm:left-auto sm:right-6 sm:bottom-6"
    >
      <div
        className={twMerge(
          "pointer-events-auto flex w-full max-w-md items-start gap-2.5 rounded-xl border px-4 py-3 text-sm shadow-2xl backdrop-blur-md",
          isSuccess
            ? "border-emerald-400/50 bg-[#071f1a]/95 text-emerald-100"
            : "border-rose-400/55 bg-[#260b12]/95 text-rose-100"
        )}
      >
        {isSuccess ? (
          <CheckCircle className="mt-0.5 size-4 shrink-0 text-emerald-400" aria-hidden="true" />
        ) : (
          <AlertTriangle className="mt-0.5 size-4 shrink-0 text-rose-400" aria-hidden="true" />
        )}
        <span className="min-w-0 flex-1 leading-snug">{toast.text}</span>
        <button
          type="button"
          onClick={onDismiss}
          aria-label="Dismiss notification"
          className="inline-flex size-6 shrink-0 items-center justify-center rounded-md text-current/70 hover:bg-white/10 hover:text-current cursor-pointer"
        >
          <XClose className="size-3.5" aria-hidden="true" />
        </button>
      </div>
    </div>
  );
}

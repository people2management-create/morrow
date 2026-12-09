"use client";

import { useEffect, useState } from "react";
import { api, type PushConfig, type PushSubscriptionPayload } from "@/lib/api";

const pwaFeatureEnabled = process.env.NEXT_PUBLIC_PWA_ENABLED === "1";

type PermissionState = NotificationPermission | "unsupported";

// The response of POST /api/push/test; kept here because lib/api.ts is owned by another track.
type TestPushResponse = { ok?: boolean; sent?: number; failed?: number };

function applicationServerKey(value: string): ArrayBuffer {
  const base64 = value.replace(/-/g, "+").replace(/_/g, "/");
  const padded = base64 + "=".repeat((4 - (base64.length % 4)) % 4);
  const binary = window.atob(padded);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
  return bytes.buffer;
}

function configPublicKey(config: PushConfig | null): string | null {
  return config?.public_key || config?.vapid_public_key || null;
}

function configEnabled(config: PushConfig | null): boolean {
  return config?.enabled === true || config?.active === true;
}

export default function PushSettings() {
  const [config, setConfig] = useState<PushConfig | null>(null);
  const [registration, setRegistration] = useState<ServiceWorkerRegistration | null>(null);
  const [subscription, setSubscription] = useState<PushSubscription | null>(null);
  const [permission, setPermission] = useState<PermissionState>("default");
  const [supported, setSupported] = useState<boolean | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [testing, setTesting] = useState(false);
  const [testNotice, setTestNotice] = useState("");
  const [testError, setTestError] = useState("");

  useEffect(() => {
    let active = true;
    const browserSupportsPush = typeof window !== "undefined"
      && window.isSecureContext
      && "serviceWorker" in navigator
      && typeof PushManager !== "undefined"
      && typeof Notification !== "undefined";

    setSupported(browserSupportsPush);
    setPermission(typeof Notification === "undefined" ? "unsupported" : Notification.permission);

    const registrationRequest = pwaFeatureEnabled && browserSupportsPush
      ? navigator.serviceWorker.getRegistration().catch(() => undefined)
      : Promise.resolve(undefined);

    void Promise.all([api<PushConfig>("/api/push/config"), registrationRequest])
      .then(async ([nextConfig, nextRegistration]) => {
        if (!active) return;
        setConfig(nextConfig);
        setRegistration(nextRegistration ?? null);
        if (nextRegistration) {
          const currentSubscription = await nextRegistration.pushManager.getSubscription();
          if (active) setSubscription(currentSubscription);
        }
      })
      .catch(() => {
        if (active) setError("푸시 설정을 확인할 수 없습니다.");
      })
      .finally(() => {
        if (active) setLoading(false);
      });

    return () => { active = false; };
  }, []);

  async function subscribe() {
    if (!registration || !configEnabled(config)) return;
    const publicKey = configPublicKey(config);
    if (!publicKey || typeof Notification === "undefined") return;

    setBusy(true);
    setError("");
    setNotice("");
    try {
      const nextPermission = await Notification.requestPermission();
      setPermission(nextPermission);
      if (nextPermission !== "granted") {
        setNotice(nextPermission === "denied"
          ? "브라우저 설정에서 이 사이트의 알림을 허용해 주세요."
          : "알림 권한이 허용되지 않았습니다.");
        return;
      }

      const existing = await registration.pushManager.getSubscription();
      const nextSubscription = existing ?? await registration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: applicationServerKey(publicKey),
      });
      const keys = nextSubscription.toJSON().keys;
      if (!keys?.p256dh || !keys.auth) {
        if (!existing) await nextSubscription.unsubscribe();
        throw new Error("구독 키를 확인할 수 없습니다.");
      }

      const payload: PushSubscriptionPayload = {
        endpoint: nextSubscription.endpoint,
        keys: { p256dh: keys.p256dh, auth: keys.auth },
      };
      try {
        await api("/api/push/subscribe", { method: "POST", body: JSON.stringify(payload) });
      } catch {
        if (!existing) await nextSubscription.unsubscribe().catch(() => false);
        throw new Error("알림 구독을 저장하지 못했습니다. 잠시 후 다시 시도해 주세요.");
      }

      setSubscription(nextSubscription);
      setNotice("이 브라우저에서 웹 푸시 알림을 받도록 등록했습니다.");
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "알림을 등록하지 못했습니다.");
    } finally {
      setBusy(false);
    }
  }

  async function unsubscribe() {
    if (!subscription) return;
    setBusy(true);
    setError("");
    setNotice("");

    let serverRemoved = false;
    try {
      await api("/api/push/subscribe", {
        method: "DELETE",
        body: JSON.stringify({ endpoint: subscription.endpoint }),
      });
      serverRemoved = true;
    } catch {
      // Still remove the browser-side subscription so the user can turn notifications off.
    }

    try {
      await subscription.unsubscribe();
      setSubscription(null);
      setNotice(serverRemoved
        ? "이 브라우저의 웹 푸시 구독을 해제했습니다."
        : "브라우저 구독은 해제했지만 서버 동기화는 확인되지 않았습니다.");
    } catch {
      setError(serverRemoved
        ? "서버 구독은 해제했지만 브라우저 설정을 업데이트하지 못했습니다."
        : "구독을 완전히 해제하지 못했습니다. 브라우저 알림 설정을 확인해 주세요.");
    } finally {
      setBusy(false);
    }
  }

  async function sendTestPush() {
    if (!subscription) return;
    setTesting(true);
    setTestError("");
    setTestNotice("");
    try {
      const result = await api<TestPushResponse>("/api/push/test", { method: "POST" });
      const sent = typeof result.sent === "number" ? result.sent : 0;
      setTestNotice(sent > 0
        ? "시험 알림을 보냈습니다. 잠시 뒤 이 기기의 알림을 확인해 주세요."
        : "시험 알림을 보냈지만 도착 여부를 확인하지 못했습니다. 기기 알림 설정을 확인해 주세요.");
    } catch (cause) {
      setTestError(cause instanceof Error ? cause.message : "시험 알림을 보내지 못했습니다.");
    } finally {
      setTesting(false);
    }
  }

  const serverEnabled = configEnabled(config);
  const publicKeyAvailable = Boolean(configPublicKey(config));
  const canSubscribe = pwaFeatureEnabled
    && supported === true
    && Boolean(registration)
    && serverEnabled
    && publicKeyAvailable
    && permission !== "denied"
    && !loading
    && !busy;

  let status = "푸시 설정을 확인하고 있습니다.";
  if (!loading) {
    if (!pwaFeatureEnabled) status = "웹 푸시 기능은 기본적으로 꺼져 있습니다.";
    else if (supported === false) status = "HTTPS와 웹 푸시를 지원하는 브라우저가 필요합니다.";
    else if (error) status = "푸시 설정을 불러오지 못했습니다.";
    else if (!serverEnabled) status = "서버에서 웹 푸시가 비활성화되어 있습니다.";
    else if (!publicKeyAvailable) status = "푸시 공개 키가 아직 준비되지 않았습니다.";
    else if (!registration) status = "서비스 워커를 사용할 수 없습니다. 보안 연결을 확인해 주세요.";
    else if (permission === "denied") status = "브라우저에서 알림이 차단되어 있습니다.";
    else if (subscription) status = "이 브라우저에서 웹 푸시 알림을 받고 있습니다.";
    else status = "이 브라우저에서 웹 푸시 알림을 켤 수 있습니다.";
  }

  return <section className="settings-section" aria-labelledby="push-settings-title">
    <div className="section-title-row"><div><h2 id="push-settings-title">웹 푸시 알림</h2><span>이 기기의 알림 권한을 관리합니다.</span></div></div>
    <div className="settings-card">
      <div className="integration-badge" aria-hidden="true">◉</div>
      <div className="settings-card-copy">
        <strong>{subscription ? "이 기기 등록됨" : "이 기기"}</strong>
        <span role="status">{status}</span>
        {error && <span role="alert">{error}</span>}
        {notice && <span role="status">{notice}</span>}
      </div>
      <button
        type="button"
        className={subscription ? "secondary-btn" : "primary-btn"}
        disabled={loading || busy || (subscription ? false : !canSubscribe)}
        onClick={() => void (subscription ? unsubscribe() : subscribe())}
      >
        {busy ? (subscription ? "해제 중…" : "등록 중…") : subscription ? "알림 끄기" : "알림 켜기"}
      </button>
    </div>
    <div className="info-banner"><span className="info-mark">i</span><p>iPhone·iPad에서는 홈 화면에 추가한 웹 앱과 운영체제의 알림 지원 여부에 따라 사용할 수 있습니다. 알림 내용에는 민감한 정보를 표시하지 않습니다.</p></div>
    <div className="settings-card">
      <div className="integration-badge" aria-hidden="true">🔔</div>
      <div className="settings-card-copy">
        <strong>시험 알림</strong>
        <span>{subscription
          ? "이 기기로 제목만 담은 시험 알림을 한 건 보냅니다."
          : "이 기기를 먼저 등록해야 시험 알림을 보낼 수 있습니다."}</span>
        {testError && <span role="alert">{testError}</span>}
        {testNotice && <span role="status">{testNotice}</span>}
      </div>
      <button
        type="button"
        className="secondary-btn"
        disabled={loading || testing || !subscription}
        onClick={() => void sendTestPush()}
      >
        {testing ? "보내는 중…" : "시험 알림 보내기"}
      </button>
    </div>
  </section>;
}

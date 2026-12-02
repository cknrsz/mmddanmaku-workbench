export function watchPortablePage() {
  let connection: EventSource | undefined;
  const confirmDeparture = (event: BeforeUnloadEvent) => {
    event.preventDefault();
    event.returnValue = true;
  };
  const disconnect = () => {
    connection?.close();
    connection = undefined;
  };
  const connect = () => {
    if (connection) return;
    connection = new EventSource("/api/v1/portable/page");
    connection.onmessage = ({ data }) => {
      if (data === "true") window.addEventListener("beforeunload", confirmDeparture);
      if (data === "false") window.removeEventListener("beforeunload", confirmDeparture);
    };
  };
  connect();
  window.addEventListener("pagehide", disconnect);
  window.addEventListener("pageshow", connect);
  return () => {
    disconnect();
    window.removeEventListener("beforeunload", confirmDeparture);
    window.removeEventListener("pagehide", disconnect);
    window.removeEventListener("pageshow", connect);
  };
}

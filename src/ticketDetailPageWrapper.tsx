import React from "react";
import { Card } from "primereact/card";

import DefaultLayout from "../../layout/DefaultLayout";
import { TicketDetailPage } from "./ticketDetail";
import { reconcileTicketWithLatestScan } from "./helpers";
import { enqueueRuntimeDeployment, enqueueRuntimeRollback, getLatestRuntimeTicketId, getRouteValue, updateRuntimeTicketStatus, usePortalDevices, usePortalPolicySettings, usePortalTemplates, usePortalTickets } from "./portalRouteState";
import { PageHeader } from "./sharedUi";
import { styles } from "./styles";
import type { Device, Finding, Ticket, TicketDevice, TicketStatus } from "./types";

type TicketDetailPageProps = Partial<React.ComponentProps<typeof TicketDetailPage>> & { devices?: Device[] };

export default function TicketDetailPageWrapper(props: TicketDetailPageProps = {}) {
  const overrideTickets = React.useMemo(() => props.ticket ? [props.ticket] : undefined, [props.ticket]);
  const { items: loadedTickets } = usePortalTickets(overrideTickets);
  const [tickets, setTicketsState] = React.useState(loadedTickets);
  React.useEffect(() => setTicketsState(loadedTickets), [loadedTickets]);
  const ticketId = getRouteValue("ticketId", "netcomply:selectedTicketId") || getLatestRuntimeTicketId();
  const ticket = tickets.find((item) => item.id === ticketId) ?? props.ticket ?? tickets[0];
  const { devices: sourceDevices, loading: devicesLoading } = usePortalDevices(props.devices);
  const { items: templates } = usePortalTemplates(props.templates);
  const { items: policySettings } = usePortalPolicySettings(props.policySettings);
  const hydratedTicket = ticket ? (devicesLoading ? ticket : reconcileTicketWithLatestScan(ticket, sourceDevices)) : undefined;
  const applyConfirmedTicket = React.useCallback((confirmedTicket: Ticket) => {
    setTicketsState((prev) => prev.map((item) => (item.id === confirmedTicket.id ? confirmedTicket : item)));
  }, []);
  const handleStatusChange = React.useCallback((id: string, status: TicketStatus, crTicket?: string) => {
    const currentTicket = hydratedTicket && hydratedTicket.id === id ? hydratedTicket : tickets.find((item) => item.id === id);
    if (!currentTicket) return;
    if (status === "Queued") {
      if (!crTicket) {
        return;
      }
      enqueueRuntimeDeployment(currentTicket, crTicket)
        .then((queueItem) => {
          if (queueItem.ticket) applyConfirmedTicket(queueItem.ticket);
          else applyConfirmedTicket({ ...currentTicket, status: "Queued" });
        })
        .catch((error: unknown) => console.error("Unable to queue deployment.", error));
      return;
    }
    updateRuntimeTicketStatus(id, status)
      .then(applyConfirmedTicket)
      .catch((error: unknown) => console.error("Unable to update ticket.", error));
  }, [applyConfirmedTicket, hydratedTicket, tickets]);
  const handlePolicyRollback = React.useCallback(async (device: TicketDevice, finding: Finding, crTicket: string) => {
    if (!hydratedTicket) return;
    const queueItem = await enqueueRuntimeRollback(hydratedTicket, crTicket, { deviceId: device.deviceId, hostname: device.hostname, policyId: finding.id });
    if (queueItem.ticket) {
      applyConfirmedTicket(queueItem.ticket);
      return;
    }
    applyConfirmedTicket({
      ...hydratedTicket,
      devices: hydratedTicket.devices.map((item) => item.deviceId !== device.deviceId ? item : {
        ...item,
        findings: item.findings.map((entry) => entry.id !== finding.id ? entry : {
          ...entry,
          policyRollback: { available: false, status: "Queued", reason: `Rollback is queued as ${queueItem.queueId}.`, queueId: queueItem.queueId },
        }),
      }),
    });
  }, [applyConfirmedTicket, hydratedTicket]);

  if (!hydratedTicket) {
    return (
      <DefaultLayout>
        <style>{styles}</style>
        <div className="netcomply-page-wrapper netcomply-ticket-detail-wrapper">
          <section className="page-content"><PageHeader title="HCC Request Details" subtitle="No request is selected for this route." /><Card className="device-detail-card"><div className="empty-row">Open this page with a request ID or select a request from Dashboard.</div></Card></section>
        </div>
      </DefaultLayout>
    );
  }

  return (
    <DefaultLayout>
      <style>{styles}</style>
      <div className="netcomply-page-wrapper netcomply-ticket-detail-wrapper">
        <TicketDetailPage
          ticket={hydratedTicket}
          templates={templates}
          policySettings={policySettings}
          onStatusChange={handleStatusChange}
          onPolicyRollback={handlePolicyRollback}
        />
      </div>
    </DefaultLayout>
  );
}

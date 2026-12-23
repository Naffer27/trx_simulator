(() => {
    "use strict";
    const preview = document.getElementById("profit-preview");
    if (!preview) return;

    const fundSelector = document.getElementById("pamm-fondo");
    if (fundSelector) fundSelector.addEventListener("change", () => fundSelector.form.requestSubmit());

    const gain = document.getElementById("profit-gain");
    const fee = document.getElementById("profit-fee");
    const retained = document.getElementById("profit-retained");
    const share = document.getElementById("profit-share");
    const broker = document.getElementById("profit-broker");
    const status = document.getElementById("profit-status");
    const originalStatus = status.textContent;
    const rows = Array.from(document.querySelectorAll("#profit-table tbody tr"));
    const wholeDollars = new Intl.NumberFormat("es-ES", {useGrouping: "always"});
    const basis = 10000n;

    function hundredths(value) {
        if (!/^\d{1,16}(?:[.,]\d{1,2})?$/.test(value)) return null;
        const [whole, fraction = ""] = value.replace(",", ".").split(".");
        return BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0"));
    }

    function decimal(value) {
        return String(value / 100n) + "." + String(value % 100n).padStart(2, "0");
    }

    function amount(cents) {
        if (cents === null) return "—";
        return wholeDollars.format(cents / 100n) + "," + String(cents % 100n).padStart(2, "0") + " USD";
    }

    function percentage(value) {
        return value === null ? "—" : decimal(value).replace(".", ",") + " %";
    }

    function validRate(input) {
        const rate = hundredths(input.value);
        return rate !== null && rate <= basis ? rate : null;
    }

    function distribute(cents, rate, traderShare, direct) {
        if (cents === null || rate === null || traderShare === null) {
            return {net: null, traderFee: null, brokerFee: null};
        }
        // Round the success fee first, then the trader's part. The broker gets the remainder.
        const commission = (cents * rate + basis / 2n) / basis;
        const traderBase = direct ? cents : commission;
        const traderFee = (traderBase * traderShare + basis / 2n) / basis;
        return {net: cents - commission, traderFee, brokerFee: commission - traderFee};
    }

    const splitTrader = document.getElementById("split-trader");
    if (splitTrader) {
        const splitBroker = document.getElementById("split-broker");
        const clientOutput = document.getElementById("split-client");
        const example = document.getElementById("split-example");
        const renderSplit = () => {
            const trader = validRate(splitTrader);
            const brokerRate = validRate(splitBroker);
            const valid = trader !== null && brokerRate !== null && trader + brokerRate <= basis;
            splitBroker.setCustomValidity(valid ? "" : "Revisa los porcentajes. La suma máxima es 100 %.");
            if (!valid) {
                clientOutput.textContent = "—";
                example.textContent = "Revisa los porcentajes. La suma máxima es 100 %.";
                return;
            }
            clientOutput.textContent = percentage(basis - trader - brokerRate);
            const parts = distribute(100000n, trader + brokerRate, trader, true);
            example.textContent = "Por 1.000 USD de ganancia repartible, el trader cobra " + amount(parts.traderFee)
                + ", el cliente conserva " + amount(parts.net) + " y Money cobra " + amount(parts.brokerFee) + ".";
        };
        splitTrader.addEventListener("input", renderSplit);
        splitBroker.addEventListener("input", renderSplit);
        renderSplit();
    }

    function render() {
        const cents = hundredths(gain.value);
        const rate = validRate(fee);
        const traderShare = validRate(share);
        for (const row of rows) {
            const selected = row.hasAttribute("aria-current");
            const rowRate = selected ? rate : hundredths(row.dataset.fee);
            const rowShare = selected ? traderShare : hundredths(row.dataset.share);
            const direct = row.dataset.direct === "1";
            const parts = distribute(cents, rowRate, rowShare, direct);
            const source = direct ? " de la ganancia" : " de la comisión";
            const brokerShare = rowRate === null || rowShare === null ? null : (direct ? rowRate : basis) - rowShare;
            const values = {
                rate: percentage(rowRate), share: percentage(rowShare) + source,
                broker: percentage(brokerShare) + source,
                net: amount(parts.net), traderFee: amount(parts.traderFee), brokerFee: amount(parts.brokerFee),
            };
            for (const cell of row.querySelectorAll("[data-col]")) cell.textContent = values[cell.dataset.col];
            if (selected) {
                document.getElementById("profit-net").textContent = values.net;
                document.getElementById("profit-trader-fee").textContent = values.traderFee;
                document.getElementById("profit-broker-fee").textContent = values.brokerFee;
            }
        }
        if (cents === null || rate === null || traderShare === null) {
            status.textContent = "Revisa los valores. Usa hasta dos decimales y porcentajes entre 0 y 100.";
        } else if (rate !== hundredths(preview.dataset.defaultFee) || traderShare !== hundredths(preview.dataset.defaultShare)) {
            status.textContent = "La fila seleccionada muestra porcentajes de simulación. Las condiciones guardadas figuran abajo.";
        } else {
            status.textContent = originalStatus;
        }
    }

    function pair(input, complement) {
        input.addEventListener("input", () => {
            const rate = validRate(input);
            complement.value = rate === null ? "" : decimal(basis - rate);
            render();
        });
    }

    function enableCopy(buttonId, source, destinationId) {
        const button = document.getElementById(buttonId);
        if (!button || preview.dataset.direct === "1") return;
        button.hidden = false;
        button.addEventListener("click", () => {
            if (validRate(source) === null) {
                source.focus();
                source.reportValidity();
                return;
            }
            const destination = document.getElementById(destinationId);
            destination.value = source.value;
            destination.focus();
        });
    }

    enableCopy("copy-public", fee, "id_public-percent");
    enableCopy("copy-client", fee, "id_client-percent");
    enableCopy("copy-contract", share, "id_contract-percent");
    pair(fee, retained);
    pair(retained, fee);
    if (preview.dataset.direct !== "1") {
        pair(share, broker);
        pair(broker, share);
    }
    gain.addEventListener("input", render);
    document.getElementById("profit-reset").addEventListener("click", () => {
        for (const input of [gain, fee, retained, share, broker]) input.value = input.defaultValue;
        render();
    });
})();

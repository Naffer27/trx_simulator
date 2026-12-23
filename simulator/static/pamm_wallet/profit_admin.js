(() => {
    "use strict";
    const preview = document.getElementById("profit-preview");
    if (!preview) return;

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

    function distribute(cents, rate, traderShare) {
        if (cents === null || rate === null || traderShare === null) {
            return {net: null, traderFee: null, brokerFee: null};
        }
        // Round the success fee first, then the trader's part. The broker gets the remainder.
        const commission = (cents * rate + basis / 2n) / basis;
        const traderFee = (commission * traderShare + basis / 2n) / basis;
        return {net: cents - commission, traderFee, brokerFee: commission - traderFee};
    }

    function render() {
        const cents = hundredths(gain.value);
        const rate = validRate(fee);
        const traderShare = validRate(share);
        for (const row of rows) {
            const selected = row.hasAttribute("aria-current");
            const rowRate = selected ? rate : hundredths(row.dataset.fee);
            const rowShare = selected ? traderShare : hundredths(row.dataset.share);
            const parts = distribute(cents, rowRate, rowShare);
            const values = {
                rate: percentage(rowRate), share: percentage(rowShare),
                broker: percentage(rowShare === null ? null : basis - rowShare),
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
        if (!button) return;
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
    pair(share, broker);
    pair(broker, share);
    gain.addEventListener("input", render);
    document.getElementById("profit-reset").addEventListener("click", () => {
        for (const input of [gain, fee, retained, share, broker]) input.value = input.defaultValue;
        render();
    });
})();

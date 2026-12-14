/**
 * Orquestrador principal de chamadas à API do Portal SPS (UI5 Bootstrap).
 * Centraliza autenticação (Service Layer / Portal), clientes, carga SAP HANA e módulos.
 */
window.PortalApp = (function () {
    "use strict";

    async function request(url, options) {
        const resp = await fetch(url, Object.assign({
            credentials: "include",
            headers: { "Content-Type": "application/json" }
        }, options || {}));

        const text = await resp.text();
        let data = {};
        try { data = text ? JSON.parse(text) : {}; } catch (e) { data = { detail: text }; }

        if (!resp.ok) {
            throw new Error(data.detail || "Erro na requisição (" + resp.status + ")");
        }
        return data;
    }

    return {
        login: function (login, senha) {
            return request("/api/login", {
                method: "POST",
                body: JSON.stringify({ login: login, senha: senha })
            });
        },
        logout: function () {
            return request("/api/logout", { method: "POST" });
        },
        me: function () {
            return request("/api/me");
        },
        listarClientes: function () {
            return request("/api/admin/clientes");
        },
        obterAtualCliente: function (clienteId) {
            return request("/api/clientes/" + clienteId + "/atual");
        },
        obterSapConfig: function () {
            return request("/api/admin/sap");
        },
        salvarSapConfig: function (dados) {
            return request("/api/admin/sap", {
                method: "PUT",
                body: JSON.stringify(dados)
            });
        },
        testarSap: function () {
            return request("/api/admin/sap/testar", { method: "POST" });
        },
        buscarSapAgora: function () {
            return request("/api/admin/sap/sincronizar", { method: "POST" });
        }
    };
})();

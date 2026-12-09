"""Serviço de recolha independente do painel.

Mantém o histórico a ser alimentado 24x7, mesmo com o Streamlit fechado:

    python collector_service.py

Lê os servidores e a secção [history] de .streamlit/secrets.toml (execute a
partir da pasta do projeto). Pode correr em simultâneo com o painel: a recolha
evita duplicar amostras (ver collect_if_due).

Para correr como serviço no Windows, use o Agendador de Tarefas ou o NSSM.
"""

import logging
import signal
import sys

import collector


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = collector.get_history_settings()
    servers = collector.load_servers_quiet()
    if not servers:
        print("Nenhum servidor encontrado em .streamlit/secrets.toml.")
        return 1

    print(
        f"A recolher {len(servers)} servidor(es) a cada "
        f"{settings['sample_interval_seconds']}s. Retenção: {settings['retention_days']} dias. "
        "Ctrl+C para terminar."
    )

    worker = collector.BackgroundCollector(
        settings["sample_interval_seconds"], settings["retention_days"]
    )

    def _stop(*_args):
        worker.stop()

    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _stop)

    worker.run()  # corre no processo principal
    return 0


if __name__ == "__main__":
    sys.exit(main())

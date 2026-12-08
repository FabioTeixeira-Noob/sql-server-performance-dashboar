
from connections import load_servers, test_connection

servers = load_servers()

for server_id, config in servers.items():

    print(f"\nTestando servidor: {server_id}")

    result = test_connection(config)

    if result["status"] == "Connected":

        print("CONEXÃO ESTABELECIDA")
        print("Servidor:", result["server"])
        print("Database:", result["database"])
        print("Login:", result["login"])
        print("Data:", result["datetime"])

    else:

        print("FALHA NA CONEXÃO")
        print("Erro:", result["error"])

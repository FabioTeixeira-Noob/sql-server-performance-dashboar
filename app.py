
import streamlit as st

from connections import load_servers, test_connection
from dashboard_utils import render_server_selector


st.set_page_config(
    page_title="SQL Server Performance Dashboard",
    page_icon="📊",
    layout="wide"
)


st.title("SQL Server Performance Dashboard")

st.caption(
    "Centralized SQL Server monitoring and performance analysis."
)


# Load configured servers
servers = load_servers()


# Server selection
selected_server = render_server_selector(servers)


if selected_server:

    st.sidebar.divider()

    if st.sidebar.button("Test Connection", use_container_width=True):

        with st.spinner("Testing SQL Server connection..."):

            result = test_connection(selected_server)

        if result["status"] == "Connected":

            st.sidebar.success("Connection successful")

            st.success(
                f"Connected to {result['server']} "
                f"using login {result['login']}"
            )

        else:

            st.sidebar.error("Connection failed")
            st.error(result["error"])


    st.subheader("Monitoring workspace")

    st.write(
        "Select a module from the sidebar:"
    )

    st.markdown("""
    - **Overview:** Server health, databases and sessions.
    - **Query Performance:** Expensive and active queries.
    - **Blocking & Deadlocks:** Blocking chains and deadlock evidence.
    - **Storage & I/O:** Database file sizes and I/O latency.
    - **Wait Statistics:** SQL Server wait categories.
    """)

    st.info(
        f"Selected server: {selected_server['name']} "
        f"({selected_server['server']})"
    )

    st.caption(
        "The dashboard performs read-only monitoring. "
        "It does not modify databases or server configuration."
    )

else:

    st.warning("Configure at least one SQL Server to continue.")

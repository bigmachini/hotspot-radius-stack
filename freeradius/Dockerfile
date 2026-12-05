FROM freeradius/freeradius-server:3.2.11

# Our clients (routers over WireGuard) and the SQL module pointing at PostgreSQL
COPY --chown=freerad:freerad raddb/clients.conf /etc/raddb/clients.conf
COPY --chown=freerad:freerad raddb/mods-available/sql /etc/raddb/mods-available/sql

# Enable the SQL module. The stock "default" site already calls "-sql" in
# authorize, accounting and post-auth, so enabling the module is enough.
RUN ln -sf ../mods-available/sql /etc/raddb/mods-enabled/sql \
 # Docker networks are IPv4-only by default; drop the IPv6 listeners or the
 # server refuses to start ("Address family not supported by protocol").
 && for f in /etc/raddb/sites-available/default /etc/raddb/sites-available/inner-tunnel; do \
      awk '/^listen[ \t]*\{/{buf=$0 "\n"; d=1; v6=0; next} \
           d>0 {buf=buf $0 "\n"; if ($0 ~ /^[ \t]*#/) next; \
                if ($0 ~ /^[ \t]*ipv6addr/) v6=1; \
                d+=gsub(/\{/,"{"); d-=gsub(/\}/,"}"); \
                if (d==0) {if (!v6) printf "%s", buf; buf=""}; next} \
           {print}' "$f" > /tmp/site && cat /tmp/site > "$f"; \
    done && rm -f /tmp/site

EXPOSE 1812/udp 1813/udp

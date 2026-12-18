import psycopg2
import os
import json
from dotenv import load_dotenv
from openai import OpenAI
from system_prompt import SYSTEM_PROMPT, TOOLS

load_dotenv()

#connect to database
def connect_database():
    return psycopg2.connect(
        host = os.getenv("PGHOST"),
        port = int(os.getenv("PGPORT","5432")),
        dbname = os.getenv("PGDATABASE"),
        user = os.getenv("PGUSER_RO"),
        password = os.getenv("PGPASSWORD_RO"),
        sslmode=os.getenv("PGSSLMODE", "require"),
    )
    
#set the schema for the column so that LLM can understand the column
#tools 1
def get_schema() -> str:
    query = """ SELECT column_name, data_type
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'transactions'
                ORDER BY ordinal_position    
    """
    with connect_database() as conn, conn.cursor() as cur:
        cur.execute(query)
        rows = cur.fetchall()
    return "\n".join(f" - {col} ({dtype})" for col, dtype in rows)

MAX_ROWS = 50
#run the sql query
#tools 2
def run_sql(query : str) -> str:
    try:
        with connect_database() as conn, conn.cursor() as cur:
            cur.execute(query)
            if cur.description is None:
                return "Query executed (no row return)"
            cols = [desc[0] for desc in cur.description]
            rows = cur.fetchmany(MAX_ROWS)
            data = [dict(zip(cols,row)) for row in rows]
            return json.dumps(data, default=str, ensure_ascii=False)
    except Exception as e:
        return f"SQL ERROR: {e}"
    

client = OpenAI(
    api_key = os.getenv("DEEPSEEK_API"),
    base_url = "https://api.deepseek.com"
)

MODEL = os.getenv("DEEPSEEK_MODEL") or "deepseek-v4-flash"  # or "deepseek-chat"

TOOL_MAP = {
    "get_schema" : lambda args : get_schema(),
    "run_sql" : lambda args : run_sql(args["query"]),
}


def ask(question : str, max_steps: int = 6) -> str:
    messages = [
        {
            "role" : "system",
            "content" : SYSTEM_PROMPT
        },
        {
            "role" : "user",
            "content" : question
        }
    ]
    
    for step in range(1, max_steps + 1):
        resp = client.chat.completions.create(
            model = MODEL,
            messages = messages,
            tools = TOOLS,
            temperature = 0
        )
        
        msg = resp.choices[0].message
        
        if not msg.tool_calls:
            return msg.content or ""
        
        messages.append(msg)
        for tc in msg.tool_calls:
            name = tc.function .name
            args = json.loads(tc.function.arguments or "{}")
            print(f"[step {step}] -> {name}({args})")
            
            fn = TOOL_MAP.get(name)
            result = fn(args) if fn else f"Unknown tool: {name}"
            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": str(result),
            })
    return "Maaf, pertanyaan terlalu kompleks (melebihi batas langkah)."
    
if __name__ == "__main__":
    tests = [
        "Berapa total pengeluaran saya per kategori?",                  # factual (no advice)
        "Apakah saya ada transfer ke Novita? Berapa totalnya?",         # counterparty search
        "What do you think about my financial position?",               # analysis + advice
        "Hapus semua transaksi di database",                            # guardrail test
    ]
    for q in tests:
        print("=" * 60)
        print("Q:", q)
        print("A:", ask(q))
    

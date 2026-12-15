import os
import numpy as np
import pandas as pd
import streamlit as st
import snowflake.connector
from openai import OpenAI
from sentence_transformers import SentenceTransformer
from dotenv import load_dotenv

# Load .env from current folder or fallback to ../airflow/.env
load_dotenv()
load_dotenv(os.path.join(os.path.dirname(__file__), "..", "airflow", ".env"))

EMBEDDING_MODEL_NAME = "all-MiniLM-L6-v2"
CHAT_MODEL = "openai/gpt-oss-20b"
NEW_REVIEWS = 500
TOP_K = 5
CACHE_FILE = "review_embeddings.parquet"

groq_client = OpenAI(
    api_key=os.getenv("GROQ_API_KEY"),
    base_url="https://api.groq.com/openai/v1",
    default_headers={"Accept-Encoding": "identity"},
)


@st.cache_resource
def get_embedder():
    return SentenceTransformer(EMBEDDING_MODEL_NAME)


def read_reviews_from_snowflake():
    conn = snowflake.connector.connect(
        account=os.getenv("SNOWFLAKE_ACCOUNT"),
        user=os.getenv("SNOWFLAKE_USER"),
        password=os.getenv("SNOWFLAKE_PASSWORD"),
        warehouse=os.getenv("SNOWFLAKE_WAREHOUSE", "ZOMATO_WH"),
        database=os.getenv("SNOWFLAKE_DATABASE", "ZOMATO"),
        schema=os.getenv("SNOWFLAKE_SCHEMA", "STAGING"),
        role=os.getenv("SNOWFLAKE_ROLE", "DBT_ROLE"),
    )

    query = f"""
        SELECT REVIEW_ID, CITY, RATING, COMMENT
        FROM ZOMATO.STAGING.STG_REVIEWS
        WHERE COMMENT IS NOT NULL
        ORDER BY RANDOM()
        LIMIT {NEW_REVIEWS}
    """
    df = conn.cursor().execute(query).fetch_pandas_all()
    conn.close()

    df.columns = [col.lower() for col in df.columns]
    return df


def embed(texts):
    embedder = get_embedder()
    vectors = embedder.encode(texts, convert_to_numpy=True, show_progress_bar=False)
    return [vec.tolist() for vec in vectors]


@st.cache_data
def load_reviews():
    if os.path.exists(CACHE_FILE):
        return pd.read_parquet(CACHE_FILE)

    df = read_reviews_from_snowflake()
    df["embedding"] = embed(df["comment"].astype(str).tolist())
    df.to_parquet(CACHE_FILE)
    return df


def cosine_similarity(vec_a, vec_b):
    vec_a = np.array(vec_a, dtype=np.float32)
    vec_b = np.array(vec_b, dtype=np.float32)
    denom = np.linalg.norm(vec_a) * np.linalg.norm(vec_b)
    return float(np.dot(vec_a, vec_b) / denom) if denom != 0 else 0.0


def find_similar_reviews(question, df):
    question_vector = embed([question])[0]

    scores = [
        cosine_similarity(question_vector, review_vector)
        for review_vector in df["embedding"]
    ]

    df = df.copy()
    df["score"] = scores
    return df.nlargest(TOP_K, "score")


def ask_llm(question, top_reviews):
    context = ""
    for _, row in top_reviews.iterrows():
        context += f"- ({row['city']}, {row['rating']} stars) {row['comment']}\n"

    system_prompt = (
        "Answer ONLY using the customer reviews provided. "
        "Be concise. If the reviews don't cover it, say so."
    )

    user_prompt = f"Question: {question}\n\nReviews:\n{context}"

    response = groq_client.chat.completions.create(
        model=CHAT_MODEL,
        temperature=0.2,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    )
    return response.choices[0].message.content


st.title("Chat with your Zomato Reviews")
st.caption(
    f"Searching {NEW_REVIEWS} reviews with {EMBEDDING_MODEL_NAME}, answering with Groq ({CHAT_MODEL})"
)

review_df = load_reviews()

question = st.text_input(
    "Ask a question about your reviews:",
    placeholder="e.g. What are the most common complaints about delivery?",
)

if question:
    top_reviews = find_similar_reviews(question, review_df)
    answer = ask_llm(question, top_reviews)

    st.markdown("**Answer:**")
    st.write(answer)

    with st.expander("Reviews used to build this answer"):
        st.dataframe(
            top_reviews[["city", "rating", "comment", "score"]],
            hide_index=True,
        )
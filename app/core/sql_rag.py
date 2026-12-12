"""Bounded read-only SQL over structured rows from the authorized document snapshot."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation, localcontext
import json
import re
import sqlite3


class SQLQuestionError(ValueError):
    pass


AGGREGATES = {"sum":"sum","total":"sum","average":"avg","mean":"avg","avg":"avg","minimum":"min","lowest":"min","min":"min","maximum":"max","highest":"max","max":"max","count":"count","how many":"count"}


def sql_intent(query):
    return bool(re.search(r"\b(?:sum|total|average|mean|avg|minimum|maximum|lowest|highest|count|how many)\b",query,re.I)
                and re.search(r"\b(?:csv|xlsx|spreadsheet|sheet|table|rows?|columns?|group by)\b",query,re.I))


def rows_for(records):
    tables=defaultdict(dict); incomplete=set()
    for r in records:
        m=r.doc.metadata
        if m.get("media_type")!="spreadsheet" or m.get("evidence_type")!="table":continue
        table=(m.get("document_id") or m.get("source_file"),m.get("source_file","Spreadsheet"),m.get("sheet",""),m.get("document_version"))
        if m.get("table_header"):continue
        # Every row must be accounted for, including old/oversized rows.
        payload=m.get("table_row_json")
        if not payload:
            if m.get("row_start") is not None:incomplete.add(table)
            continue
        try:
            row=json.loads(payload)
            if not isinstance(row,dict) or not row or any(not isinstance(k,str) or not isinstance(v,str) for k,v in row.items()):raise ValueError()
            number=int(m["row_start"])
            if number in tables[table] and tables[table][number][0]!=row:raise ValueError()
            tables[table][number]=(row,r)
        except (ValueError,KeyError,TypeError):incomplete.add(table)
    return tables,incomplete


def find_column(fragment,columns):
    fragment=fragment.strip().strip(" \"'`?.!").casefold()
    exact=[c for c in columns if c.casefold()==fragment]
    if len(exact)==1:return exact[0]
    # Longest literal column names win, never fuzzy-match unknown columns.
    matches=[c for c in columns if re.search(r"(?<!\w)"+re.escape(c.casefold())+r"(?!\w)",fragment)]
    if matches:
        matches.sort(key=len,reverse=True)
        if len(matches)==1 or len(matches[0])>len(matches[1]):return matches[0]
    raise SQLQuestionError("Specify an exact, unambiguous column name.")


def parse_query(query,columns):
    match=re.search(r"\b(how many|sum|total|average|mean|avg|minimum|maximum|lowest|highest|min|max|count)\b",query,re.I)
    if not match:raise SQLQuestionError("SQL RAG supports sum, average, count, minimum and maximum.")
    if re.search(r"\b(?:join|union|having|distinct|select|insert|delete|update|drop|alter|pragma|attach|drop\s+table|order\s+by)\b|;",query,re.I):
        raise SQLQuestionError("Use a natural-language aggregate on one spreadsheet. Arbitrary SQL is not accepted.")
    op=AGGREGATES[match.group().casefold()]
    tail=query[match.end():].strip()
    target=re.split(r"\b(?:from|in|where|group by)\b",tail,maxsplit=1,flags=re.I)[0].strip()
    col=None if op=="count" and re.fullmatch(r"(?:all\s+)?(?:rows?|records?|entries)?",target,re.I) else find_column(target,columns)
    group_match=re.search(r"\bgroup by\s+(.+?)(?=\s+where\b|$)",query,re.I)
    group=find_column(group_match[1],columns) if group_match else None
    where_match=re.search(r"\bwhere\s+(.+?)(?=\s+group by\b|$)",query,re.I)
    where=None
    if where_match:
        clause=where_match[1].strip().rstrip("?")
        cond=re.fullmatch(r"(.+?)\s*(=|!=|>=|<=|>|<)\s*(.+)",clause)
        if not cond:raise SQLQuestionError("Use one filter such as where Product = Alpha or where Price > 100.")
        raw=cond[3].strip()
        if re.search(r"\s+(?:and|or)\s+",raw,re.I) and not (raw.startswith(('"',"'")) and raw.endswith(raw[0])):
            raise SQLQuestionError("Only one explicit filter is supported.")
        where=(find_column(cond[1],columns),cond[2],raw.strip(" \"'"))
    return op,col,group,where


def number(value):
    try:
        n=Decimal(str(value).strip())
        if n.is_finite() and len(n.as_tuple().digits)<=50 and abs(n.adjusted())<=100:return n
    except (InvalidOperation,ValueError,TypeError):pass
    return None


def aggregate_class(op):
    class Aggregate:
        def __init__(self):self.count=0;self.total=Decimal(0);self.min=None;self.max=None
        def step(self,value):
            n=number(value)
            if n is None:return
            with localcontext() as c:
                c.prec=512
                self.count+=1;self.total+=n
                self.min=n if self.min is None else min(self.min,n)
                self.max=n if self.max is None else max(self.max,n)
        def finalize(self):
            if not self.count:return None
            with localcontext() as c:
                c.prec=40
                result={"sum":self.total,"avg":self.total/self.count,"min":self.min,"max":self.max}[op]
            return str(result)
    return Aggregate


def decimal_compare(left,right):
    a,b=number(left),number(right)
    if a is None or b is None:return None
    return (a>b)-(a<b)


def select_table(query,tables,incomplete):
    # Select exact file/sheet mention, otherwise require a single eligible table.
    available=set(tables)|incomplete
    if not available:raise SQLQuestionError("No structured spreadsheet rows are indexed. Upload a CSV or XLSX file.")
    q=query.casefold()
    names=[t for t in available if t[1].casefold() in q]
    matches=[t for t in (names or available) if t[2] and re.search(r"(?<!\w)"+re.escape(t[2].casefold())+r"(?!\w)",q)]
    chosen=matches or names or list(available)
    if len(chosen)!=1:raise SQLQuestionError("Multiple spreadsheets or sheets match. Specify the filename and sheet, or apply filters.")
    table=chosen[0]
    if table in incomplete:raise SQLQuestionError("The table contains rows without complete structured metadata. Re-upload the spreadsheet before exact SQL analysis.")
    return table


def run_sql(query,records,max_rows=20000):
    tables,incomplete=rows_for(records)
    table=select_table(query,tables,incomplete)
    rows=tables[table]
    if not rows or len(rows)>max_rows:raise SQLQuestionError("The selected table is empty or exceeds the SQL row limit.")
    columns=list(dict.fromkeys(c for row,_ in rows.values() for c in row))
    if len(columns)>200:raise SQLQuestionError("The selected table exceeds the SQL column limit.")
    op,col,group,where=parse_query(query,columns)
    mapped={c:f"c{i}" for i,c in enumerate(columns)}
    con=sqlite3.connect(":memory:")
    try:
        for kind in ("sum","avg","min","max"):con.create_aggregate("dec_"+kind,1,aggregate_class(kind))
        con.create_function("dec_compare",2,decimal_compare,deterministic=True)
        con.execute("CREATE TABLE rows (row_number INTEGER, "+", ".join(f"{v} TEXT" for v in mapped.values())+")")
        con.executemany("INSERT INTO rows VALUES ("+",".join("?" for _ in range(len(columns)+1))+")",
                        [(num,*[row.get(c) for c in columns]) for num,(row,_) in sorted(rows.items())])
        con.execute("PRAGMA query_only=ON")
        # The SQL grammar is fixed; only mapped identifiers and bound values enter it.
        clause="";params=[]
        if where:
            field,operator,value=where
            if operator in {">","<",">=","<="} or number(value) is not None:
                if number(value) is None:raise SQLQuestionError("Ordered comparisons require a numeric filter value.")
                clause=f" WHERE dec_compare({mapped[field]}, ?) {operator} 0";params=[value]
            else:
                clause=f" WHERE {mapped[field]} {operator} ? COLLATE NOCASE";params=[value]
        target=mapped[col] if col else "*"
        selected="COUNT("+target+")" if op=="count" else f"dec_{op}({target})"
        group_sql=mapped[group] if group else ""
        sql="SELECT "+(group_sql+", " if group else "")+selected+", COUNT(*) FROM rows"+clause+(f" GROUP BY {group_sql} ORDER BY {group_sql} LIMIT 101" if group else "")
        results=con.execute(sql,params).fetchall()
        matched=con.execute("SELECT row_number FROM rows"+clause+" ORDER BY row_number",params).fetchall()
    finally:con.close()
    if len(results)>100:raise SQLQuestionError("The group-by result exceeds 100 groups. Narrow the query.")
    ids=[r[0] for r in matched]
    title=table[1]+(f" / {table[2]}" if table[2] else "")
    label=f"{op.upper()}({col or 'rows'})"
    lines=[f"Exact read-only SQL result for {title}",f"Operation: {label}"+(f" grouped by {group}" if group else ""),f"Matched rows: {len(ids)} of {len(rows)}"]
    if where:lines.append(f"Filter: {where[0]} {where[1]} {where[2]}")
    for result in results:
        if group:lines.append(f"{group}={result[0] if result[0] is not None else '(missing)'}: {result[1] if result[1] is not None else 'no numeric values'} ({result[2]} rows)")
        else:lines.append(f"{label} = {result[0] if result[0] is not None else 'no numeric values'}")
    if not results:lines.append("No matching groups.")
    if op!="count":lines.append("Numeric cells only; missing and nonnumeric values excluded. Means may be rounded.")
    if op=="count" and col:lines.append("Counts nonmissing column values.")
    meta={"source_file":table[1],"document_id":table[0],"document_version":table[3],"media_type":"spreadsheet","evidence_type":"sql_result",
          "retrieval_channels":["sql"],"query_branches":["sql_rag"],"matched_rows":len(ids),"table_rows":len(rows),
          "sql_operation":op,"sql_column":col,"sql_group_by":group,"sql_template":sql}
    if table[2]:meta["sheet"]=table[2]
    if ids:meta.update(row_start=min(ids),row_end=max(ids),row_range_kind="bounds_of_matched_rows")
    meta["source_chunk_ids"]=[rows[i][1].id for i in ids[:100]]
    return "\n".join(lines),{"content":"\n".join(lines),"metadata":meta,"score":None}

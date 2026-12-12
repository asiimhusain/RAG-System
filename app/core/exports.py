"""Generate bounded downloadable exports of saved answers using plain text only."""
import csv
import html
import io
import re

def spreadsheet_cell(value):
    value=str(value or "")
    return "'"+value if value.lstrip().startswith(("=","+","-","@","\t","\r")) else value

def export_rows(row):
    yield ("Question",row["query"])
    yield ("Answer",row["answer"])
    for source in row.get("docs",[]):
        meta=source.get("metadata",{})
        title=f"{meta.get('citation_id','Source')} | {meta.get('source_file','Unknown')}"
        if meta.get("page_start"):title+=f" | page {meta['page_start']}"
        yield title,source.get("content","")

def export_answer(row,fmt):
    rows=[tuple(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]"," ",str(v)) for v in pair) for pair in export_rows(row)]
    if sum(len(str(a))+len(str(b)) for a,b in rows)>500000:
        raise ValueError("Export is too large")
    if fmt=="csv":
        stream=io.StringIO(newline="")
        writer=csv.writer(stream)
        writer.writerow(["Section","Content"])
        writer.writerows((spreadsheet_cell(a),spreadsheet_cell(b)) for a,b in rows)
        return stream.getvalue().encode("utf-8-sig"),"text/csv; charset=utf-8"
    if fmt=="docx":
        from docx import Document
        doc=Document();doc.add_heading("RAG answer",0)
        for title,content in rows:
            doc.add_heading(title,level=1);doc.add_paragraph(content)
        result=io.BytesIO();doc.save(result)
        return result.getvalue(),"application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if fmt=="pdf":
        import pymupdf as pdf
        result=io.BytesIO()
        markup="<h1>RAG answer</h1>"+"".join("<h2>"+html.escape(a)+"</h2><p>"+html.escape(b).replace("\n","<br>")+"</p>" for a,b in rows)
        story=pdf.Story(markup,user_css="body {font-size:11pt; overflow-wrap:anywhere;} h2 {font-size:14pt;}")
        writer=pdf.DocumentWriter(result)
        try:
            for _ in range(100):
                page=writer.begin_page(pdf.Rect(0,0,595,842))
                more,_=story.place(pdf.Rect(40,40,555,802))
                story.draw(page);writer.end_page()
                if not more:break
            else:raise ValueError("PDF is too large")
        finally:writer.close()
        return result.getvalue(),"application/pdf"
    raise ValueError("Unsupported export format")

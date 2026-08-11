import sys, os, zipfile
W=sys.argv[1]
arc=os.path.join(W,"Proj_archive.zip")
ref=open(os.path.join(W,"archive.sha"),"rb").read()
print("  diskteki dosyalar:", sorted(n for n in os.listdir(W) if n!="archive.sha"))
print("  arsiv bozulmamis mi:", open(arc,"rb").read()==ref if os.path.isfile(arc) else "ARSIV YOK!")
try:
    z=zipfile.ZipFile(arc); print("  testzip:", z.testzip(), "| girdi:", len(z.namelist()))
except Exception as e: print("  ACILAMIYOR:", e)
print("  kaynak dosya duruyor mu:", os.path.isfile(os.path.join(W,"Proj.blend")))
print("  yetim .part:", [n for n in os.listdir(W) if n.endswith(".part")])

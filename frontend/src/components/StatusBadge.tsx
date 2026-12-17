export default function StatusBadge({value}:{value:string}){
  const color=['COMPLETED','APPROVED'].includes(value)?'bg-emerald-100 text-emerald-800':['REJECTED'].includes(value)?'bg-red-100 text-red-700':['IN_APPROVAL','PENDING','SUBMITTED'].includes(value)?'bg-blue-100 text-blue-800':['DRAFT','SAVED'].includes(value)?'bg-slate-100 text-slate-600':'bg-amber-100 text-amber-800';
  const label:Record<string,string>={SAVED:'Saved',SUBMITTED:'Submitted',PENDING:'Pending',IN_APPROVAL:'Pending',APPROVED:'Approved',REJECTED:'Rejected',DRAFT:'Draft',COMPLETED:'Completed'};
  return <span className={`badge ${color}`}>{label[value]||value.replaceAll('_',' ')}</span>;
}

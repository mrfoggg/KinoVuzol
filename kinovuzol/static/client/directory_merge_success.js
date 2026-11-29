const companyCard = document.getElementById("merged-company");
const channel = new BroadcastChannel(companyCard.dataset.mergeChannel);
channel.postMessage("merged");
channel.close();
window.location.replace(companyCard.href);
